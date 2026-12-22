"""Staff-only company lookup and sales. Keep order fees independent of item joins."""
import csv
from datetime import date, datetime, time, timedelta

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, F, Q, Sum, Value
from django.db.models.functions import Coalesce, NullIf
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, render
from django.utils import timezone

from .models import DailyReceipt, DailySubscription, Order, OrderItem, Redemption, Restaurant


def company(request):
    if not request.user.has_perm("orders.view_operations"):
        raise PermissionDenied
    query = request.GET.get("q", "").strip()[:100]
    shops = Restaurant.objects.order_by("name", "pk").values(
        "id", "name", "registration_number", "approved", "city", "pincode",
        "address", "phone", "email", "accepting_orders", "dailyaccess__enabled",
    )
    if query:
        shops = shops.filter(Q(name__icontains=query) | Q(city__icontains=query)
                             | Q(pincode=query) | Q(registration_number__iexact=query)
                             | Q(phone=query))
    context = dict(admin.site.each_context(request), title="Company operations", q=query)
    if request.GET.get("shop"):
        try:
            shop = get_object_or_404(shops, pk=int(request.GET["shop"]))
        except (ValueError, OverflowError):
            return HttpResponseBadRequest("Invalid shop.")
        orders = Order.objects.filter(restaurant_id=shop["id"]).order_by("-created_at")
        daily = DailySubscription.objects.filter(plan__food__restaurant_id=shop["id"])
        context.update(shop=shop, page=Paginator(orders.values(
            "pk", "daily_order_number", "created_at", "status", "order_type",
            "gateway_payment_status", "refund_status"), 25).get_page(request.GET.get("page")),
            daily=Paginator(daily.order_by("-pk").values("pk", "title", "state", "delivered", "days", "slot"),
                            20).get_page(request.GET.get("dp")))
    else:
        context.update(page=Paginator(shops, 25).get_page(request.GET.get("page")))
    return render(request, "ramjicart/company.html", context)


def category_rows(items, daily):
    # Historical rows lack snapshots. Label their current-menu fallback separately.
    regular = items.annotate(label=Coalesce(NullIf("sale_category", Value("")),
        "food__category__name", Value("Uncategorised"))).values("label").annotate(
        sales=Sum("line_total"), lines=Count("pk")).order_by("label")
    rows = [("Orders", row["label"], row["lines"], row["sales"]) for row in regular]
    for field, amount, source in [
        ("sale_category", F("goods") - F("extra_sales"), "Daily packs"),
        ("extra_category", F("extra_sales"), "Daily extras"),
    ]:
        qs = daily if field == "sale_category" else daily.filter(extra_sales__gt=0)
        for row in qs.values(field).annotate(sales=Sum(amount), lines=Count("pk")).order_by(field):
            rows.append((source, row[field] or "Historical / unclassified", row["lines"], row["sales"]))
    return rows


def sales(request):
    if not request.user.has_perm("orders.view_sales_report"):
        raise PermissionDenied
    today = timezone.localdate()
    try:
        first = date.fromisoformat(request.GET.get("start") or str(today.replace(day=1)))
        last = date.fromisoformat(request.GET.get("end") or str(today))
        if not 0 <= (last - first).days <= 365:
            raise ValueError
        start = timezone.make_aware(datetime.combine(first, time.min))
        end = timezone.make_aware(datetime.combine(last + timedelta(days=1), time.min))
        shop_id = int(request.GET.get("shop") or 0)
        if not 0 <= shop_id < 2**63:
            raise ValueError
    except (ValueError, OverflowError):
        return HttpResponseBadRequest("Check dates (maximum 366 days) and restaurant ID.")
    shop = get_object_or_404(Restaurant, pk=shop_id) if shop_id else None
    orders = Order.objects.filter(status=Order.Status.COMPLETED, created_at__gte=start, created_at__lt=end)
    daily = DailyReceipt.objects.filter(day__gte=first, day__lte=last)
    if shop:
        orders = orders.filter(restaurant=shop)
        daily = daily.filter(subscription__plan__food__restaurant=shop)
    items = OrderItem.objects.filter(order__in=orders)
    rows = category_rows(items, daily)
    totals = orders.aggregate(**{key: Sum(key, default=0) for key in (
        "item_total", "delivery_fee", "platform_fee", "commission_amount", "customer_total", "restaurant_payout"
    )}, count=Count("id"))
    receipts = daily.aggregate(goods=Sum("goods", default=0), fee=Sum("fee", default=0),
                               credit=Sum("advance_used", default=0), count=Count("id"))
    discount = Redemption.objects.filter(order__in=orders, released=False).aggregate(total=Sum("amount", default=0))["total"]
    summary = [
        ("Gross goods sales", totals["item_total"] + receipts["goods"]),
        ("Delivery fees", totals["delivery_fee"] + receipts["fee"]),
        ("Platform fees", totals["platform_fee"]),
        ("Regular order discounts", discount),
        ("Regular order commission", totals["commission_amount"]),
        ("Regular restaurant payout", totals["restaurant_payout"]),
        ("Regular customer total", totals["customer_total"]),
        ("Daily goods", receipts["goods"]), ("Daily delivery fees", receipts["fee"]),
        ("Daily advance applied", receipts["credit"]),
        ("Daily handover amount", receipts["goods"] + receipts["fee"] - receipts["credit"]),
    ]
    legacy = items.filter(sale_category="").count()
    if request.GET.get("download") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="sales-{first}-{last}.csv"'
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow(["Start", first, "End", last, "Shop ID", shop_id or "All"])
        writer.writerow(["Regular completed", totals["count"], "Daily delivered", receipts["count"]])
        writer.writerow(["Historical order lines using current category", legacy])
        writer.writerow(["Source", "Category", "Lines", "Gross sales INR"])
        for source, label, lines, amount in rows:
            if label.lstrip().startswith(("=", "+", "-", "@")) or label.startswith(("\t","\r","\n")):
                label = "'" + label
            writer.writerow([source, label, lines, amount])
        writer.writerow([])
        writer.writerow(["Independent figures (do not add)", "INR"])
        writer.writerows(summary)
        return response
    return render(request, "ramjicart/sales.html", dict(admin.site.each_context(request),
        title="Category sales & charges", rows=rows, summary=summary, first=str(first), last=str(last),
        shop=shop, regular=totals["count"], daily=receipts["count"], legacy=legacy))
