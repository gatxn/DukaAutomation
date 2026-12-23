"""Brings rows from before 0012 in line with it."""
from django.db import migrations
from django.db.models import F

# The three samples every shop was given at signup (shop/seed.py). They were stored as ordinary products,
# so the assistant offered them to real customers.
SAMPLES = [('Linen shirt · White', 45000), ('Kitenge tote bag', 28000), ('Leather sandals', 55000)]

def backfill(apps, schema_editor):
    Order = apps.get_model('shop', 'Order')
    Product = apps.get_model('shop', 'Product')
    Conversation = apps.get_model('shop', 'Conversation')
    # Only products still attached to a sample conversation, never one a merchant happened to name the same.
    seeded = Conversation.objects.filter(is_demo=True, product__isnull=False).values('product_id')
    for name, price in SAMPLES:
        Product.objects.filter(name=name, price=price, id__in=seeded).update(is_demo=True)
    # The old expiry sweep had already put this stock back.
    Order.objects.filter(payment_status='expired').update(stock_released=True)
    # Delivered orders used to keep the label of the step before.
    Order.objects.filter(fulfillment_status='delivered').update(status='Delivered')
    # Until now a verified Snippe event was the only way a live order could become paid.
    Order.objects.filter(is_demo=False, payment_status='paid').update(payment_method='snippe')
    # Cancelling a paid order used to keep its stock and leave no trace of the refund that was due.
    for order in Order.objects.filter(is_demo=False, payment_status='paid', fulfillment_status='cancelled', stock_released=False):
        if order.product_id:
            Product.objects.filter(id=order.product_id).update(stock=F('stock') + order.quantity)
        order.stock_released = True
        order.attention = f'Cancelled after the customer paid. Refund TZS {order.total:,}, then mark it refunded.'
        order.save(update_fields=['stock_released', 'attention'])

def noop(apps, schema_editor):
    pass

class Migration(migrations.Migration):
    dependencies = [('shop', '0012_live_blockers')]
    operations = [migrations.RunPython(backfill, noop)]
