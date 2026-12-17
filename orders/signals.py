from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from .models import Order
from .push_notifications import notify_order_status


@receiver(pre_save, sender=Order)
def capture_previous_order_status(sender, instance, **kwargs):
    if hasattr(instance, "_previous_status"):
        return
    if not instance.pk:
        instance._previous_status = None
        return
    instance._previous_status = (
        sender.objects.filter(pk=instance.pk).values_list("status", flat=True).first()
    )


@receiver(post_save, sender=Order)
def notify_order_status_change(sender, instance, created, **kwargs):
    if created:
        if instance.status == Order.Status.PLACED:
            notify_order_status(instance.pk, instance.status)
        return
    if getattr(instance, "_previous_status", None) != instance.status:
        notify_order_status(instance.pk, instance.status)
