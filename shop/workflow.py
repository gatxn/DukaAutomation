import logging
import re
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import quote, urlsplit
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.core.exceptions import ValidationError
from .models import Conversation, Message, Product, Order, Connection, WebhookEvent, Job
from .providers import call, email_owner, sales_reply, reawap_send, ProviderError

logger = logging.getLogger(__name__)

# How long stock is held for an unpaid order. The hold must outlast the payment link plus Snippe's own
# webhook delay, otherwise a customer can pay for an order that has already been given up.
CHECKOUT_LINK = timedelta(minutes=60)
CHECKOUT_GRACE = timedelta(minutes=15)
AWAITING_LINK_HOLD = timedelta(minutes=30)
# A shop without Snippe is paid by hand, often on delivery, so the merchant needs days rather than minutes.
MANUAL_PAYMENT_HOLD = timedelta(hours=72)

# Waits before trying a job again after a provider hiccup; after the last one it is reported as failed.
RETRY_DELAYS = (timedelta(seconds=20), timedelta(seconds=90))

MEDIA_REPLY = ("Samahani, siwezi kufungua picha, sauti au faili hapa. Tafadhali andika ujumbe wako, au subiri mhudumu wa duka akujibu.\n"
    "Sorry, I can't open photos, voice notes or files here. Please type your message, or wait for someone from the shop to reply.")
FALLBACK_REPLY = ("Asante kwa ujumbe wako. Mhudumu wa duka atakujibu hivi karibuni.\n"
    "Thank you for your message. Someone from the shop will reply to you soon.")
MEDIA_NAMES = {'image':'photo','audio':'voice note','voice':'voice note','video':'video','document':'document','sticker':'sticker','location':'location','contact':'contact card','contacts':'contact card'}
SILENT_TYPES = {'reaction','system','call'} # Nothing a person would expect an answer to.

def alert_owner(shop,text):
    """Emails the shop owner when email is set up; the workspace shows the same thing either way."""
    from .connections import enqueue
    if settings.RESEND_API_KEY and shop.owner.email:
        enqueue(shop,'alert',f'alert-{uuid.uuid4()}',{'text':text})

def flag_conversation(conversation,reason):
    """Marks a chat as waiting for a person. True only when it was not already waiting, so one
    customer sending ten messages alerts the owner once."""
    chats=Conversation.objects.filter(id=conversation.id)
    first=bool(chats.filter(attention='').update(attention=reason[:200]))
    if first:
        alert_owner(conversation.shop,'A customer is waiting for a reply from a person. Open your Inbox to answer them.')
    else:
        chats.update(attention=reason[:200])
    return first

def can_message(conversation,connection):
    """Whether WhatsApp would accept a free-form message to this customer right now."""
    if conversation.is_demo or not conversation.phone:
        return False
    if connection.uses_reawap:
        return True
    recent=bool(conversation.last_inbound_at) and timezone.now()-conversation.last_inbound_at<timedelta(hours=23)
    return recent and bool(connection.uses_meta or connection.ghala_token)

def confirm_payment(order,connection):
    """Tells the customer their money arrived. Queued at most once per order."""
    from .connections import enqueue
    enqueue(connection.shop,'send',f'paid-{order.id}',{'conversation_id':order.conversation_id,'text':f'Payment confirmed / Malipo yamethibitishwa. Order #{order.id}: TZS {order.total:,}. Thank you!','transactional':True})

def https_url(value):
    try:
        u=urlsplit(value)
        return u.scheme=='https' and bool(u.hostname) and not u.username and not u.password
    except (ValueError,TypeError):
        return False

def checkout(order,connection):
    if order.is_demo or not order.conversation or not order.conversation.phone:
        raise ProviderError('Checkout is available for real WhatsApp orders only.')
    if order.fulfillment_status==Order.FULFILLMENT_CANCELLED:
        raise ProviderError('This order was cancelled.')
    if order.payment_status==Order.PAYMENT_EXPIRED:
        raise ProviderError('This order expired before it was paid. Ask the customer to order again.')
    if order.payment_status!=Order.PAYMENT_PENDING:
        raise ProviderError('This order is already paid.')
    if order.checkout_url:
        return order.checkout_url
    if not connection.public_url or not connection.snippe_secret:
        raise ProviderError('Add your public URL and Snippe webhook secret in Settings first.')
    if order.total<500:
        raise ProviderError('Snippe checkout requires at least TZS 500.')
    payload={'amount':order.total,'currency':'TZS','allowed_methods':['mobile_money'],'allow_custom_amount':False,'customer':{'name':order.name,'phone':order.conversation.phone},'webhook_url':f'{connection.public_url}/webhooks/snippe/{connection.webhook_id}/','description':f'{connection.shop.name} · Order #{order.id}','metadata':{'order_id':str(order.id),'shop_id':str(order.shop_id),'payment_key':str(order.payment_key)},'expires_in':int(CHECKOUT_LINK.total_seconds())}
    result=call('Snippe','/api/v1/sessions',connection.snippe_token,payload,key=order.payment_key).get('data',{})
    reference=result.get('reference','')
    url=result.get('checkout_url') or result.get('payment_link_url','')
    if not isinstance(reference,str) or not reference or len(reference)>150 or not https_url(url) or len(url)>1000:
        raise ProviderError('Snippe did not return a valid checkout. Check the provider dashboard before retrying.')
    held_until=timezone.now()+CHECKOUT_LINK+CHECKOUT_GRACE
    Order.objects.filter(id=order.id).update(checkout_reference=reference,checkout_url=url,reserved_until=held_until)
    order.checkout_reference,order.checkout_url,order.reserved_until=reference,url,held_until
    return url

def close_checkout(order,connection):
    """Stops the customer paying through a link the order no longer needs."""
    try:
        call('Snippe','/api/v1/sessions/'+quote(order.checkout_reference,safe='')+'/cancel',connection.snippe_token,{})
    except ProviderError as exc:
        if exc.status not in (400,404): # Already paid, expired or cancelled: nothing left to close.
            raise

def verify_payment(event,connection):
    if event.event_type!='payment.completed':
        return # Failed/expired events cannot downgrade a confirmed payment.
    data=event.payload.get('data',{})
    metadata=data.get('metadata',{}) if isinstance(data,dict) else {}
    try:
        order=Order.objects.get(shop=connection.shop,is_demo=False,payment_key=metadata.get('payment_key'),id=int(metadata.get('order_id')),checkout_reference__gt='')
    except (ValueError,TypeError,Order.DoesNotExist,ValidationError):
        raise ProviderError('Payment metadata does not match an order in this shop.') from None
    if str(metadata.get('shop_id'))!=str(order.shop_id) or data.get('status')!='completed' or data.get('amount')!={'value':order.total,'currency':'TZS'}:
        raise ProviderError('Payment amount, currency or merchant reference does not match.')
    verified=call('Snippe','/api/v1/sessions/'+quote(order.checkout_reference,safe=''),connection.snippe_token).get('data',{})
    if verified.get('reference')!=order.checkout_reference or verified.get('status')!='completed' or verified.get('amount')!=order.total or verified.get('currency')!='TZS':
        raise ProviderError('Snippe has not verified this checkout as completed for the expected amount.',transient=True)
    if verified.get('metadata',{}).get('payment_key')!=str(order.payment_key):
        raise ProviderError('Checkout metadata does not match this order.')
    from .connections import enqueue
    with transaction.atomic():
        outcome=order.settle(Order.METHOD_SNIPPE,str(data.get('reference','')))
        if outcome=='paid' and order.conversation_id:
            confirm_payment(order,connection)
        elif outcome=='cancelled' and order.conversation_id:
            text=(f'Tumepokea malipo yako ya TZS {order.total:,}, lakini oda #{order.id} ilikuwa imeghairiwa. Duka litawasiliana nawe kuhusu kurudishiwa pesa.\n'
                f'We received your payment of TZS {order.total:,}, but order #{order.id} had been cancelled. The shop will contact you about a refund.')
            enqueue(connection.shop,'send',f'paid-{order.id}',{'conversation_id':order.conversation_id,'text':text,'transactional':True})
        if order.attention and outcome!='duplicate':
            alert_owner(connection.shop,f'A payment on order #{order.id} needs your attention. Open the order for details.')

def at_path(payload,path):
    value=payload
    for part in path.split('.'):
        if not part or not isinstance(value,dict) or part not in value:
            raise ProviderError('Ghala event does not match the saved field mapping. Review Developer → Events and update Settings.')
        value=value[part]
    return value

def receive(event,connection):
    if event.event_type!='message.received':
        return # Status events retained for review; delivery schema is not assumed.
    if not connection.mapping_confirmed:
        raise ProviderError('Confirm the Ghala incoming-event field mapping in Settings, then retry this event.')
    values={}
    for key,path in connection.ghala_map.items():
        if path:
            try:
                values[key]=at_path(event.payload,path)
            except ProviderError:
                if key not in ('text','name'): # Photos and voice notes carry no text; a customer may have no name.
                    raise
    phone=str(values.get('phone','')).lstrip('+')
    text=values.get('text')
    external=values.get('message_id')
    unreadable=text is None or text==''
    if not re.fullmatch(r'[1-9]\d{7,14}',phone) or not (unreadable or isinstance(text,str) and len(text)<=10000) or not isinstance(external,str) or not 1<=len(external)<=255:
        raise ProviderError('Unsupported message: verify phone, text and message ID paths. Only incoming text is handled automatically.')
    raw_time=values.get('timestamp')
    try:
        sent=datetime.fromtimestamp(float(raw_time),tz=dt_timezone.utc) if isinstance(raw_time,(int,float)) or str(raw_time).isdigit() else parse_datetime(str(raw_time))
        if not sent or timezone.is_naive(sent) or sent>timezone.now()+timezone.timedelta(minutes=5):
            raise ValueError()
    except (ValueError,OverflowError,OSError):
        raise ProviderError('Ghala timestamp must map to Unix seconds or an ISO-8601 date with timezone.') from None
    if unreadable:
        # Ghala does not document its media events, so say so to the merchant but do not auto-reply on a guess.
        return _store_media(connection,phone,'message','',external,sent,values.get('name'),'Sent something Duka cannot read. Open Ghala to see it.',reply=False)
    _store_inbound(connection,phone,text,external,sent,values.get('name'))

def receive_meta(event,connection):
    """A text message delivered by Meta's WhatsApp Cloud API webhook (shape: entry[].changes[].value.messages[]).
    The webhook view stores just the one message plus the sender's profile name on the event."""
    message=event.payload.get('message')
    kind=message.get('type') if isinstance(message,dict) else None
    if not isinstance(kind,str) or kind in SILENT_TYPES:
        return
    phone=str(message.get('from','')).lstrip('+')
    body=message.get(kind)
    text=body.get('body' if kind=='text' else 'caption') if isinstance(body,dict) else None
    external=message.get('id')
    if not re.fullmatch(r'[1-9]\d{7,14}',phone) or (kind=='text' and (not isinstance(text,str) or not 1<=len(text)<=10000)) or not isinstance(external,str) or not 1<=len(external)<=255:
        raise ProviderError('Unsupported WhatsApp message: only incoming text is handled automatically.')
    try:
        sent=datetime.fromtimestamp(int(message.get('timestamp')),tz=dt_timezone.utc)
        if sent>timezone.now()+timezone.timedelta(minutes=5):
            raise ValueError()
    except (ValueError,TypeError,OverflowError,OSError):
        raise ProviderError('WhatsApp message has an invalid timestamp.') from None
    if kind!='text':
        name=MEDIA_NAMES.get(kind,'message')
        return _store_media(connection,phone,name,text,external,sent,event.payload.get('name'),f'Sent a {name} that Duka cannot show. Ask them to type their message.')
    _store_inbound(connection,phone,text,external,sent,event.payload.get('name'))

def receive_reawap(event,connection):
    """An inbound text from Reawap's `message.received` webhook (envelope: id, type, createdAt, numberId, data)."""
    data=event.payload.get('data')
    kind=data.get('type') if isinstance(data,dict) else None
    if not isinstance(kind,str) or data.get('direction')!='inbound' or kind in SILENT_TYPES:
        return
    chat=str(data.get('chatId') or '')
    if '@g.us' in chat or '@newsletter' in chat or '@broadcast' in chat:
        return # Never auto-reply into groups or channels.
    phone=str(data.get('from','')).lstrip('+')
    text=data.get('text')
    external=data.get('id')
    if not re.fullmatch(r'[1-9]\d{7,14}',phone) or (kind=='text' and (not isinstance(text,str) or not 1<=len(text)<=10000)) or not isinstance(external,str) or not 1<=len(external)<=255:
        raise ProviderError('Unsupported WhatsApp message: only incoming text from a phone number is handled automatically.')
    try:
        sent=parse_datetime(str(data.get('createdAt')))
        if not sent or timezone.is_naive(sent) or sent>timezone.now()+timezone.timedelta(minutes=5):
            raise ValueError()
    except (ValueError,OverflowError):
        raise ProviderError('Reawap message has an invalid timestamp.') from None
    contact=data.get('contact')
    contact=contact.get('name') if isinstance(contact,dict) else None
    if kind!='text':
        name=MEDIA_NAMES.get(kind,'message')
        return _store_media(connection,phone,name,text,external,sent,contact,f'Sent a {name}. Open WhatsApp on the linked phone to see it, then reply here.')
    _store_inbound(connection,phone,text,external,sent,contact)

def _store_media(connection,phone,name,caption,external,sent,sender,reason,reply=True):
    """Keeps a photo, voice note or file in the chat and hands it to a person, because the assistant reads text only."""
    from .connections import enqueue
    body=f'[{name.capitalize()}]'+(f' {caption[:2000]}' if isinstance(caption,str) and caption else '')
    with transaction.atomic():
        message=_store_inbound(connection,phone,body,external,sent,sender,kind=Message.KIND_MEDIA)
        if not message or name=='sticker':
            return
        conversation=message.conversation
        first=flag_conversation(conversation,reason)
        if first and reply and connection.agent_enabled and replies_ready(connection) and not conversation.human:
            enqueue(connection.shop,'send',f'media-{message.id}',{'conversation_id':conversation.id,'text':MEDIA_REPLY,'agent':True})

def _store_inbound(connection,phone,text,external,sent,name,kind=Message.KIND_TEXT):
    """Returns the new message, or None for one already stored."""
    from .connections import enqueue
    with transaction.atomic():
        conversation,_=Conversation.objects.get_or_create(shop=connection.shop,phone=phone,defaults={'name':str(name or phone)[:80],'preview':text[:200],'is_demo':False})
        message,created=Message.objects.get_or_create(conversation=conversation,external_id=external,defaults={'direction':'in','body':text,'delivery_status':'received','kind':kind})
        if created and (not conversation.last_inbound_at or sent>=conversation.last_inbound_at):
            conversation.last_inbound_at=sent
            conversation.preview=text[:200]
            conversation.save(update_fields=['last_inbound_at','preview'])
            if kind!=Message.KIND_TEXT:
                pass
            elif connection.agent_enabled and not conversation.human:
                enqueue(connection.shop,'agent',f'agent-{message.id}',{'conversation_id':conversation.id,'message_id':message.id})
            else:
                flag_conversation(conversation,'New message waiting for your reply.')
        return message if created else None

def quote_text(product,quantity,address,delivery):
    return f'{quantity} × {product.name}\nTZS {product.price*quantity:,} + delivery TZS {delivery:,}\nTotal / Jumla: TZS {product.price*quantity+delivery:,}\nDelivery / Mahali: {address}\nReply CONFIRM or THIBITISHA to place this order, or tell us what to change.'

def replies_ready(connection):
    # Ghala also answers customers itself unless its native auto-replies are off; the direct Meta
    # connection has no second agent to conflict with.
    return connection.uses_meta or connection.uses_reawap or connection.ghala_auto_reply_disabled

def newer_text(conversation,message):
    # A photo or voice note never cancels the answer to the text around it.
    return conversation.messages.filter(direction='in',kind=Message.KIND_TEXT,id__gt=message.id).exists()

def agent_job(job,connection):
    conversation=Conversation.objects.get(id=job.payload['conversation_id'],shop=job.shop)
    message=Message.objects.get(id=job.payload['message_id'],conversation=conversation,direction='in')
    # Once an order exists its stock is reserved, so the customer must get the payment link even if they
    # have written again since. Any other answer is dropped in favour of the newer message.
    order=Order.objects.filter(shop=job.shop,origin_key=f'inbound-{message.id}').first()
    if conversation.human or not connection.agent_enabled or not replies_ready(connection) or (not order and newer_text(conversation,message)):
        return
    if not connection.uses_reawap and (not conversation.last_inbound_at or (timezone.now()-conversation.last_inbound_at).total_seconds()>=23*3600):
        raise ProviderError('The WhatsApp reply window has ended. Use an approved template in Ghala.')
    if not job.result:
        if order or (message.body.strip().upper() in {'CONFIRM','THIBITISHA'} and conversation.quote):
            if not order:
                with transaction.atomic():
                    conversation=Conversation.objects.select_for_update().get(id=conversation.id)
                    q=conversation.quote
                    if not q or conversation.human:
                        return
                    product=Product.objects.filter(id=q['product_id'],shop=job.shop,is_demo=False).first()
                    if not product or product.price!=q['unit_price'] or connection.shop.delivery!=q['delivery'] or (timezone.now().timestamp()-q['created'])>1800:
                        conversation.quote={}
                        conversation.save(update_fields=['quote'])
                        job.result={'text':'The quote has expired or the price changed. Please ask for a new quote before confirming.'}
                    elif not Product.objects.filter(id=product.id,shop=job.shop,stock__gte=q['quantity']).update(stock=F('stock')-q['quantity']):
                        conversation.quote={}
                        conversation.save(update_fields=['quote'])
                        job.result={'text':'Sorry, that quantity is no longer available. Please choose another quantity or product.'}
                    else:
                        order=Order.objects.create(shop=job.shop,conversation=conversation,name=conversation.name,item=product.name,total=product.price*q['quantity']+q['delivery'],is_demo=False,product=product,quantity=q['quantity'],unit_price=product.price,delivery_fee=q['delivery'],delivery_address=q['address'],origin_key=f'inbound-{message.id}',reserved_until=timezone.now()+(AWAITING_LINK_HOLD if connection.snippe_token else MANUAL_PAYMENT_HOLD))
                        conversation.quote={}
                        conversation.save(update_fields=['quote'])
            if order:
                text=f'Order #{order.id} reserved / Oda imehifadhiwa. Total: TZS {order.total:,}.'
                if connection.snippe_token:
                    text+='\nPay securely / Lipa hapa: '+checkout(order,connection)
                else:
                    text+='\nThe shop will provide payment instructions. Payment is not yet confirmed.'
                    flag_conversation(conversation,f'New order #{order.id}. Tell the customer how to pay, then record the payment.')
                job.result={'text':text}
        else:
            history=[{'role':'user' if m.direction=='in' else 'assistant','content':m.body} for m in reversed(list(conversation.messages.order_by('-id')[:20]))]
            plan=sales_reply(connection,history)
            text=plan['reply']
            with transaction.atomic():
                conversation=Conversation.objects.select_for_update().get(id=conversation.id)
                if conversation.human or newer_text(conversation,message):
                    return
                conversation.quote={}
                pending_quote={}
                if plan['intent']=='offer_order':
                    product=Product.objects.get(shop=job.shop,id=plan['product_id'],is_demo=False)
                    pending_quote={'product_id':product.id,'unit_price':product.price,'quantity':plan['quantity'],'delivery':connection.shop.delivery,'address':plan['delivery_address'],'created':timezone.now().timestamp()}
                    text=quote_text(product,plan['quantity'],plan['delivery_address'],connection.shop.delivery)
                if plan['intent']=='handoff':
                    conversation.human=True
                conversation.save(update_fields=['quote','human'])
                job.result={'text':text,'handoff':plan['intent']=='handoff','quote':pending_quote}
                if plan['intent']=='handoff':
                    flag_conversation(conversation,'The assistant handed this customer to you.')
        job.save(update_fields=['result'])
    # A human taking over or a newer message cancels a stale generated answer.
    conversation.refresh_from_db()
    connection.refresh_from_db()
    if not connection.agent_enabled or not replies_ready(connection) or (conversation.human and not job.result.get('handoff')) or (not order and newer_text(conversation,message)):
        return
    send(job,connection,{'conversation_id':conversation.id,'text':job.result['text'],'agent':True})
    if job.result.get('quote'):
        # Only accepted, current offers are eligible for customer confirmation.
        with transaction.atomic():
            current=Conversation.objects.select_for_update().get(id=conversation.id)
            if not current.human and not newer_text(current,message):
                current.quote=job.result['quote']
                current.save(update_fields=['quote'])

def send(job,connection,payload):
    conversation=Conversation.objects.get(id=payload['conversation_id'],shop=job.shop,is_demo=False)
    # Reawap is a linked device, so it has no 24-hour customer-service window; the official routes do.
    if connection.uses_reawap:
        # Photos are not sent through Reawap yet; the text still goes out.
        reawap_send(connection.reawap_token,conversation.phone,payload['text'],key=job.key,raw=False)
        Message.objects.get_or_create(conversation=conversation,external_id='duka-'+job.key,defaults={'direction':'out','body':payload['text'],'delivery_status':'accepted'})
        return
    if not conversation.last_inbound_at or (timezone.now()-conversation.last_inbound_at).total_seconds()>=24*3600:
        raise ProviderError('The WhatsApp 24-hour reply window has ended. Use an approved template in Ghala.')
    if connection.uses_meta:
        body={'messaging_product':'whatsapp','recipient_type':'individual','to':conversation.phone,'type':'text','text':{'body':payload['text'],'preview_url':False}}
        if payload.get('media_url'):
            body={'messaging_product':'whatsapp','recipient_type':'individual','to':conversation.phone,'type':'image','image':{'link':payload['media_url'],'caption':payload['text'][:1024]}}
        result=call('Meta',f'/{settings.WHATSAPP_GRAPH_VERSION}/{connection.meta_phone_number_id}/messages',connection.meta_token,body,key=job.key)
        if not result.get('messages'):
            raise ProviderError('WhatsApp did not confirm message acceptance. Retry with the same queued job.')
        Message.objects.get_or_create(conversation=conversation,external_id='duka-'+job.key,defaults={'direction':'out','body':payload['text'],'media_url':payload.get('media_url',''),'delivery_status':'accepted'})
        return
    body={'to':conversation.phone,'type':'text','text':payload['text']}
    if payload.get('media_url'):
        body={'to':conversation.phone,'type':'image','media_url':payload['media_url'],'media_caption':payload['text']}
    result=call('Ghala','/api/v2/messages',connection.ghala_token,body,key=job.key)
    if not result.get('id'):
        raise ProviderError('Ghala did not confirm message acceptance. Retry with the same queued job.')
    Message.objects.get_or_create(conversation=conversation,external_id='duka-'+job.key,defaults={'direction':'out','body':payload['text'],'media_url':payload.get('media_url',''),'delivery_status':'accepted'})

def expire_reservations():
    """Releases stock reserved by live orders whose payment window has passed
    without payment. Safe to call repeatedly/concurrently: each order is locked and re-checked
    before release, and mark_expired() only ever fires once per order (pending -> expired)."""
    now=timezone.now()
    released=0
    for order_id in list(Order.objects.filter(is_demo=False,payment_status=Order.PAYMENT_PENDING,reserved_until__isnull=False,reserved_until__lt=now).values_list('id',flat=True)):
        with transaction.atomic():
            order=Order.objects.select_for_update().get(id=order_id)
            if order.payment_status!=Order.PAYMENT_PENDING or not order.reserved_until or order.reserved_until>=timezone.now():
                continue
            if order.mark_expired():
                order.release_stock()
                released+=1
    return released

def process(job):
    connection=Connection.objects.select_related('shop').get(shop=job.shop)
    if job.kind=='webhook':
        event=WebhookEvent.objects.get(id=job.payload['event_id'],shop=job.shop)
        if event.provider=='ghala':
            receive(event,connection)
        elif event.provider=='meta':
            receive_meta(event,connection)
        elif event.provider=='reawap':
            receive_reawap(event,connection)
        else:
            verify_payment(event,connection)
    elif job.kind=='agent':
        agent_job(job,connection)
    elif job.kind=='send':
        send(job,connection,job.payload)
    elif job.kind=='close_checkout':
        close_checkout(Order.objects.get(id=job.payload['order_id'],shop=job.shop),connection)
    elif job.kind=='alert':
        if job.shop.owner.email:
            email_owner(job.shop.owner.email,job.shop.name,job.payload['text'],connection.public_url,job.key)
    else:
        raise ProviderError('Unknown queued job type.')

def can_repeat(job,exc):
    """Whether trying again could help without a customer ever getting the same message twice."""
    if not isinstance(exc,ProviderError) or not exc.transient or job.attempts>len(RETRY_DELAYS):
        return False
    if exc.rejected:
        return True
    # Timed out mid-send, so it may have gone through. Ghala and Reawap ignore a repeat with the same
    # Idempotency-Key; Meta has no such key.
    sending=job.kind=='send' or (job.kind=='agent' and bool(job.result))
    return not (sending and Connection.objects.get(shop=job.shop).uses_meta)

def give_up(job):
    """A job has failed for good: make sure the merchant sees it and the customer is not left in silence."""
    from .connections import enqueue
    if job.kind in ('agent','send'):
        conversation=Conversation.objects.filter(id=job.payload.get('conversation_id'),shop=job.shop,is_demo=False).first()
        if not conversation:
            return
        if job.kind=='send' or job.result:
            flag_conversation(conversation,'A WhatsApp message to this customer was not delivered. See Connection activity in Settings.')
            return
        message=Message.objects.filter(id=job.payload.get('message_id'),conversation=conversation).first()
        if not message:
            return
        order=Order.objects.filter(shop=job.shop,origin_key=f'inbound-{message.id}',payment_status=Order.PAYMENT_PENDING,checkout_url='').first()
        if order:
            # The customer has ordered but no payment link could be made: give the merchant time to take payment by hand.
            Order.objects.filter(id=order.id).update(reserved_until=timezone.now()+MANUAL_PAYMENT_HOLD)
            flag_conversation(conversation,f'Order #{order.id} was placed, but the payment link could not be created. Tell the customer how to pay.')
        elif conversation.human or newer_text(conversation,message):
            return
        else:
            flag_conversation(conversation,'The assistant could not answer. Please reply to this customer.')
        connection=Connection.objects.get(shop=job.shop)
        if not conversation.human and connection.agent_enabled and replies_ready(connection) and can_message(conversation,connection):
            enqueue(job.shop,'send',f'fallback-{job.id}',{'conversation_id':conversation.id,'text':FALLBACK_REPLY,'agent':True})
    elif job.kind=='webhook':
        event=WebhookEvent.objects.filter(id=job.payload.get('event_id'),shop=job.shop,provider='snippe',event_type='payment.completed').first()
        data=event.payload.get('data') if event else None
        metadata=data.get('metadata') if isinstance(data,dict) else None
        if not isinstance(metadata,dict):
            return
        try:
            order=Order.objects.filter(shop=job.shop,is_demo=False,payment_key=metadata.get('payment_key')).exclude(payment_status__in=(Order.PAYMENT_PAID,Order.PAYMENT_REFUNDED)).first()
        except (ValidationError,ValueError,TypeError):
            return
        if order:
            Order.objects.filter(id=order.id).update(attention='Snippe reported a payment that Duka could not verify. Check your Snippe dashboard before you deliver or cancel.')
            alert_owner(job.shop,f'A payment on order #{order.id} needs your attention. Open the order for details.')

def run_job(job):
    """Runs one claimed job and records its outcome. Returns an error string, or None on success."""
    try:
        process(job)
    except Exception as exc:
        # Never log raw provider payloads, customer messages, or secrets.
        error=str(exc) if isinstance(exc,ProviderError) else 'Processing failed. Check configuration and retry. Technical error type: '+type(exc).__name__
        if can_repeat(job,exc):
            Job.objects.filter(id=job.id).update(status='pending',error=error[:500],locked_at=None,available_at=timezone.now()+RETRY_DELAYS[max(job.attempts,1)-1])
            return error[:500]
        Job.objects.filter(id=job.id).update(status='failed',error=error[:500],locked_at=None)
        try:
            give_up(job)
        except Exception:
            logger.exception('could not report failed job %s',job.id)
        return error[:500]
    Job.objects.filter(id=job.id).update(status='done',error='',locked_at=None)
    return None
