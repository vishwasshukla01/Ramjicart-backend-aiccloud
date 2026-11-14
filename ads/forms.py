from decimal import Decimal

from django import forms
from .models import Ad


class AdApprovalForm(forms.Form):
    rate_per_view = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0"))
    rate_per_click = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0"))
    rate_per_like = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0"))
    total_budget = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0"))
    daily_budget_cap = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0"), required=False)


class AdPaymentForm(forms.Form):
    amount = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.01"))
    reference = forms.CharField(max_length=180)


class AdRejectForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea, max_length=5000)


class AdAdminForm(forms.ModelForm):
    target_pincodes = forms.CharField(
        widget=forms.TextInput(attrs={"placeholder": "110001, 560001 or ALL"}),
        help_text="Comma-separated six digit PIN codes, or ALL.",
    )

    class Meta:
        model = Ad
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and not self.is_bound:
            self.initial["target_pincodes"] = ", ".join(self.instance.target_pincodes or [])

    def clean_target_pincodes(self):
        raw = self.cleaned_data["target_pincodes"]
        values = [part.strip() for part in raw.split(",") if part.strip()]
        if len(values) == 1 and values[0].upper() == "ALL":
            return ["ALL"]
        if not values or any(len(value) != 6 or not value.isdigit() for value in values):
            raise forms.ValidationError("Enter six digit PIN codes, separated by commas, or ALL.")
        return values
