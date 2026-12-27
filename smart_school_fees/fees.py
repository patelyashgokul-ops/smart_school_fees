from math import isfinite

from odoo import api, Command, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


def link(model, **kw):
    return fields.Many2one(model, **({"required": True, "ondelete": "restrict", "check_company": True} | kw))


class Plan(models.Model):
    _name = "school.fee.plan"
    _inherit = "school.owned"
    _description = "Fee plan version"

    name = fields.Char(required=True)
    year_id = link("school.year")
    grade_id = link("school.grade")
    version = fields.Integer(required=True, default=1)
    currency_id = fields.Many2one("res.currency", required=True, default=lambda self: self.env.company.currency_id)
    line_ids = fields.One2many("school.fee.line", "plan_id", string="Installment details")
    total = fields.Monetary(compute="_total", string="Before tax")
    _key = models.Constraint("UNIQUE(company_id,year_id,grade_id,name,version)", "This plan version exists.")
    _positive = models.Constraint("CHECK(version > 0)", "Version must be positive.")

    @api.depends("line_ids.amount")
    def _total(self):
        for r in self:
            r.total = sum(r.line_ids.mapped("amount"))

    def _editable(self):
        self._serialize()
        if self.env["school.billing.run"].sudo().search_count([("plan_id", "in", self.ids)]):
            raise UserError(self.env._("Billing has started. Use a new plan version."))

    def write(self, vals):
        self._editable()
        return super().write(vals)


class PlanLine(models.Model):
    _name = "school.fee.line"
    _inherit = "school.owned"
    _description = "Fee component"
    _order = "installment, id"

    plan_id = link("school.fee.plan", ondelete="cascade")
    name = fields.Char(required=True)
    installment = fields.Integer(default=1, required=True)
    due_date = fields.Date(required=True)
    currency_id = fields.Many2one(related="plan_id.currency_id")
    amount = fields.Monetary(required=True)
    account_id = link("account.account", domain=[("account_type", "in", ["income", "income_other"])])
    tax_ids = fields.Many2many("account.tax", check_company=True, domain=[("type_tax_use", "=", "sale")])
    _unique = models.Constraint("UNIQUE(plan_id,installment,name)", "Repeated fee component.")
    _positive = models.Constraint("CHECK(installment > 0 AND amount > 0)", "Enter positive amounts and installments.")

    @api.constrains("plan_id", "amount", "account_id", "tax_ids")
    def _validate(self):
        self.plan_id._editable()
        for r in self:
            if (not isfinite(r.amount) or r.currency_id.is_zero(r.amount)
                    or r.account_id.account_type not in ("income", "income_other")
                    or any(t.type_tax_use != "sale" for t in r.tax_ids)):
                raise ValidationError(self.env._("Check the income account, fee amount and taxes."))

    def write(self, vals):
        self.plan_id._editable()
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _before_delete(self):
        self.plan_id._editable()


class Billing(models.Model):
    _name = "school.billing.run"
    _description = "Student installment statement"
    _inherit = "school.owned"
    _rec_name = "enrollment_id"
    _order = "id desc"

    enrollment_id = link("school.enrollment", index=True)
    plan_id = link("school.fee.plan")
    installment = fields.Integer(required=True, default=1)
    invoice_date = fields.Date(required=True, default=fields.Date.context_today)
    invoice_id = link("account.move", readonly=True, required=False, copy=False)
    currency_id = fields.Many2one(related="plan_id.currency_id")
    state = fields.Selection(related="invoice_id.state")
    billed = fields.Monetary(compute="_figures")
    credits = fields.Monetary(compute="_figures")
    balance = fields.Monetary(compute="_figures")
    payment_history_ids = fields.Many2many("account.payment", readonly=True, copy=False)
    settlement = fields.Text(compute="_figures", string="Current allocations")
    _key = models.Constraint("UNIQUE(enrollment_id,plan_id,installment)", "Open the existing installment.")
    _invoice = models.Constraint("UNIQUE(invoice_id)", "Invoice already linked.")

    def _components(self):
        self.ensure_one()
        e, p = self.enrollment_id, self.plan_id
        e.check_access("read")
        p.check_access("read")
        if e.grade_id != p.grade_id or e.year_id != p.year_id or self.company_id != self.env.company:
            raise UserError(self.env._("Plan grade, school and year must match the enrollment."))
        lines = p.line_ids.filtered(lambda l: l.installment == self.installment)
        if not lines or len(set(lines.mapped("due_date"))) != 1:
            raise UserError(self.env._("Use an existing installment with one due date for all its components."))
        return lines

    @api.model_create_multi
    def create(self, vals_list):
        rows = super().create([dict(v, invoice_id=False, payment_history_ids=[]) for v in vals_list])
        for r in rows:
            r.plan_id._serialize()
            r._components()
        return rows

    def write(self, vals):
        raise AccessError(self.env._("Use Prepare invoice to bill a scheduled installment."))

    def _remember_payment(self, payment):
        super().write({"payment_history_ids": [Command.link(payment.id)]})

    def action_prepare(self):
        self.ensure_one()
        self.check_access("write")
        self._serialize()
        lines = self._components()
        if not self.invoice_id:
            e, p = self.enrollment_id, self.plan_id
            invoice = self.env["account.move"].with_context({}, allowed_company_ids=[self.company_id.id],
                default_move_type="out_invoice").create({
                    "move_type": "out_invoice", "company_id": self.company_id.id,
                    "partner_id": e.billing_partner_id.id, "currency_id": p.currency_id.id,
                    "invoice_origin": f"{e.sudo().display_name} / {p.name} v{p.version} / {self.installment}",
                    "invoice_date": self.invoice_date, "invoice_payment_term_id": False,
                    "invoice_date_due": lines[0].due_date,
                    "invoice_line_ids": [Command.create({
                        "name": l.name, "account_id": l.account_id.id, "quantity": 1,
                        "price_unit": l.amount, "tax_ids": [Command.set(l.tax_ids.ids)]}) for l in lines],
                })
            super().write({"invoice_id": invoice.id})
        return {"type": "ir.actions.act_window", "res_model": "account.move", "view_mode": "form",
                "res_id": self.invoice_id.id, "target": "current"}

    def _posted(self):
        self.ensure_one()
        invoice = self.invoice_id
        if not invoice or invoice.state != "posted":
            return self.env["account.move"]
        return invoice | invoice.reversal_move_ids.filtered(
            lambda m: m.state == "posted" and m.move_type == "out_refund" and m.currency_id == invoice.currency_id)

    def _balance(self):
        return self.currency_id.round(sum(
            m.amount_residual if m.move_type == "out_invoice" else -m.amount_residual for m in self._posted()))

    @api.depends("payment_history_ids.state", "invoice_id.matched_payment_ids.state", "invoice_id.state", "invoice_id.amount_residual", "invoice_id.amount_total",
                 "invoice_id.reversal_move_ids.state", "invoice_id.reversal_move_ids.amount_total",
                 "invoice_id.reversal_move_ids.amount_residual")
    def _figures(self):
        for r in self:
            posted = r._posted()
            r.billed = r.invoice_id.amount_total if posted else 0
            r.credits = sum((posted - r.invoice_id).mapped("amount_total"))
            r.balance = r._balance() if posted else 0
            rows = []
            if posted:
                for _, amount, aml in r.invoice_id._get_reconciled_invoices_partials()[0]:
                    move = aml.move_id
                    kind = ("Credit" if move.move_type == "out_refund" else
                            "Payment" if move.origin_payment_id or move.statement_line_id else "Adjustment")
                    rows.append(f"{kind} · {move.name} · {move.date} · {r.currency_id.name} {amount:,.2f}")
                for payment in (r.payment_history_ids | r.invoice_id.matched_payment_ids) - r.invoice_id._get_reconciled_payments():
                    label = self.env._("Cancelled") if payment.state == "canceled" else self.env._("Unapplied")
                    rows.append(f"{label} · {payment.name} · {payment.date} · {payment.currency_id.name} {payment.amount:,.2f}")
                rows.extend(f"Credit note · {m.name} · open {m.amount_residual:,.2f}" for m in posted - r.invoice_id)
            r.settlement = "\n".join(rows) or self.env._("No current allocations")

    def action_receipts(self):
        self.ensure_one()
        self.check_access("read")
        payments = self.invoice_id._get_reconciled_payments() if self._posted() else False
        if not payments:
            raise UserError(self.env._("No reconciled payment is currently linked."))
        return payments.action_print_receipt()


class Invoice(models.Model):
    _inherit = "account.move"

    school_run_ids = fields.One2many("school.billing.run", "invoice_id", readonly=True, copy=False,
                                    groups="smart_school_fees.group_billing")

    @api.constrains("partner_id", "move_type", "company_id", "currency_id", "reversed_entry_id")
    def _check_school_account(self):
        for move in self.sudo():
            for run in move.school_run_ids | move.reversed_entry_id.school_run_ids:
                if (move.company_id != run.company_id or move.currency_id != run.currency_id
                        or move.partner_id != run.enrollment_id.billing_partner_id
                        or move.move_type != ("out_invoice" if run.invoice_id == move else "out_refund")):
                    raise ValidationError(self.env._("Retain the school invoice's billing contact, type and currency."))



class Enrollment(models.Model):
    _inherit = "school.enrollment"
    _rec_names_search = ["pupil_label"]

    # A billing clerk can look up a pupil without reading the full student file.
    pupil_label = fields.Char(compute="_compute_pupil_label", store=True)

    @api.depends("student_id.name", "student_id.admission_no", "year_id.name")
    def _compute_pupil_label(self):
        for row in self:
            row.pupil_label = f"{row.student_id.display_name} · {row.year_id.name}"

    @api.depends("pupil_label")
    def _compute_display_name(self):
        for row in self:
            row.display_name = row.pupil_label


class PaymentRegister(models.TransientModel):
    _inherit = "account.payment.register"

    def _reconcile_payments(self, to_process, edit_mode=False):
        result = super()._reconcile_payments(to_process, edit_mode=edit_mode)
        # Retain the wizard's association when a payment is later unapplied.
        # This history never determines the billed amount or current residual.
        for item in to_process:
            payment = item["payment"]
            for run in item["to_reconcile"].sudo().move_id.school_run_ids:
                if payment.company_id == run.company_id:
                    run._remember_payment(payment)
        return result

