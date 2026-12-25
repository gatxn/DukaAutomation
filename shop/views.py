import json
import logging
import secrets
from datetime import timedelta
from functools import wraps
from django.conf import settings
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, connection as db_connection, transaction
from django.db.models import F, Prefetch, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import conditional_page, require_GET, require_POST, require_safe
from .forms import ProductForm, ProductEditForm, ShopForm, SignupForm, OtpVerifyForm, OtpSetPasswordForm
from .models import (Shop, Product, Conversation, Message, Order, Connection, Membership, UserProfile, OtpCode, OtpSend,
    ROLE_OWNER, ROLE_MANAGER, ROLE_AGENT, OTP_PURPOSE_SIGNUP, OTP_PURPOSE_RESET, OTP_CHANNEL_EMAIL, OTP_PHONE_CHANNELS, OTP_CHANNEL_CHOICES)
from .permissions import shop_for_user, role_for
from .providers import send_otp, ProviderError
from .audit import log_action
from .clientip import client_ip, is_public
from . import inline
from .seed import seed_demo

logger = logging.getLogger(__name__)

OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN_SECONDS = 60
OTP_MAX_PER_HOUR = 5

def _generate_otp():
    return f'{secrets.randbelow(1000000):06d}'

def _deliver_otp(request, channel, destination, code):
    """Sends a code, or returns why not. The only way a code leaves the platform, so signup, password
    reset and 'resend' all share the same limits."""
    now = timezone.now()
    address = client_ip(request)
    OtpSend.objects.filter(created_at__lt=now-timedelta(days=2)).delete()
    # Recorded before counting, so requests arriving together see each other instead of all slipping through.
    sent = OtpSend.objects.create(channel=channel, destination=destination.lower(), ip_address=address)
    others = OtpSend.objects.exclude(id=sent.id)
    last_hour = others.filter(created_at__gte=now-timedelta(hours=1))
    error = None
    if last_hour.filter(destination=sent.destination, created_at__gte=now-timedelta(seconds=OTP_RESEND_COOLDOWN_SECONDS)).exists():
        error = 'Please wait a bit before requesting another code.'
    elif last_hour.filter(destination=sent.destination).count() >= OTP_MAX_PER_HOUR:
        error = 'Too many codes requested. Try again later.'
    elif is_public(address) and last_hour.filter(ip_address=address).count() >= settings.OTP_IP_HOURLY_LIMIT:
        error = 'Too many codes requested. Try again later.'
    elif channel in OTP_PHONE_CHANNELS and others.filter(channel__in=OTP_PHONE_CHANNELS, created_at__gte=now-timedelta(days=1)).count() >= settings.OTP_DAILY_LIMIT:
        logger.error('Daily limit of %s phone verification codes reached', settings.OTP_DAILY_LIMIT)
        error = 'Phone codes are not available right now. Use email, or try again later.'
    if error:
        sent.delete()
        return error
    try:
        send_otp(channel, destination, code)
    except ProviderError as exc:
        if not exc.transient: # Refused outright, so nothing was sent or charged.
            sent.delete()
        return str(exc)
    return None

def _resend_otp(request, otp):
    """Shared by signup_verify and password_reset_verify's 'resend' action."""
    code = _generate_otp()
    error = _deliver_otp(request, otp.channel, otp.destination, code)
    if error:
        return error
    otp.code_hash = make_password(code)
    otp.last_sent_at = timezone.now()
    otp.expires_at = timezone.now() + timedelta(seconds=settings.OTP_TTL_SECONDS)
    otp.attempts = 0
    otp.save(update_fields=['code_hash','last_sent_at','expires_at','attempts'])
    return None

def _check_otp(otp, code):
    """Returns an error string, or None on success. Increments attempts as a side effect."""
    if otp.attempts >= OTP_MAX_ATTEMPTS:
        return 'Too many incorrect attempts. Request a new code.'
    if not check_password(code, otp.code_hash):
        otp.attempts += 1
        otp.save(update_fields=['attempts'])
        return 'That code is incorrect.'
    return None

def api(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({'error':'Please sign in.'}, status=401)
        if request.method == 'POST':
            if request.content_type == 'multipart/form-data':
                request.payload = request.POST
                return view(request, *args, **kwargs)
            try:
                request.payload = json.loads(request.body)
                if not isinstance(request.payload, dict):
                    raise ValueError()
            except (ValueError, UnicodeDecodeError):
                return JsonResponse({'error':'Invalid JSON object.'}, status=400)
        return view(request, *args, **kwargs)
    return wrapped

def signup(request):
    form = SignupForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        channel = form.cleaned_data['channel']
        destination = form.cleaned_data['email'] if channel == OTP_CHANNEL_EMAIL else form.cleaned_data['phone']
        pending_user = form.save(commit=False)  # hashes the password without touching the DB
        code = _generate_otp()
        send_error = _deliver_otp(request, channel, destination, code)
        if send_error:
            form.add_error(None, send_error)
            return render(request, 'signup.html', {'form':form})
        otp = OtpCode.objects.create(purpose=OTP_PURPOSE_SIGNUP, channel=channel, destination=destination,
            code_hash=make_password(code), pending_username=pending_user.username,
            pending_password_hash=pending_user.password,
            expires_at=timezone.now()+timedelta(seconds=settings.OTP_TTL_SECONDS))
        log_action(request, 'otp_requested', result='ok', purpose=OTP_PURPOSE_SIGNUP, channel=channel)
        return redirect('signup_verify', token=otp.token)
    return render(request, 'signup.html', {'form':form})

def signup_verify(request, token):
    otp = get_object_or_404(OtpCode, token=token, purpose=OTP_PURPOSE_SIGNUP, consumed_at__isnull=True)
    expired = otp.expires_at < timezone.now()
    resend_error = None
    form = OtpVerifyForm(request.POST or None)
    if request.method == 'POST' and 'resend' in request.POST:
        resend_error = _resend_otp(request, otp)
        expired = False
        form = OtpVerifyForm()
    elif request.method == 'POST' and not expired and form.is_valid():
        check_error = _check_otp(otp, form.cleaned_data['code'])
        if check_error:
            form.add_error(None, check_error)
        else:
            try:
                with transaction.atomic():
                    user = User(username=otp.pending_username, password=otp.pending_password_hash)
                    if otp.channel == OTP_CHANNEL_EMAIL:
                        user.email = otp.destination
                    user.save()
                    UserProfile.objects.create(user=user,
                        phone=otp.destination if otp.channel in OTP_PHONE_CHANNELS else '',
                        phone_verified=otp.channel in OTP_PHONE_CHANNELS,
                        email_verified=otp.channel == OTP_CHANNEL_EMAIL)
                    shop = Shop.objects.create(owner=user, name='Mlimani Shop')
                    Membership.objects.create(shop=shop, user=user, role=ROLE_OWNER)
                    seed_demo(shop)
                    otp.consumed_at = timezone.now()
                    otp.save(update_fields=['consumed_at'])
            except IntegrityError:
                form.add_error(None, 'That username was just taken. Go back and choose another.')
            else:
                log_action(request, 'signup_completed', shop=shop, actor=user, result='ok', channel=otp.channel)
                login(request, user, backend='django.contrib.auth.backends.ModelBackend')
                return redirect('workspace')
    return render(request, 'signup_verify.html', {'form':form, 'otp':otp, 'expired':expired, 'resend_error':resend_error})

def _available_channels(user):
    """Only channels the account actually verified — at signup, or never (existing accounts
    from before this feature shipped have no profile at all and offer nothing)."""
    profile = getattr(user, 'profile', None)
    channels = []
    if not profile:
        return channels
    if user.email and profile.email_verified:
        channels.append(OTP_CHANNEL_EMAIL)
    if profile.phone and profile.phone_verified:
        # The number was proven at signup, so any phone channel can reach its owner.
        channels.extend(OTP_PHONE_CHANNELS)
    return channels

def password_reset_request(request):
    username = ''
    available_channels = []
    checked_user = None
    error = None
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        try:
            checked_user = User.objects.get(username=username)
        except User.DoesNotExist:
            checked_user = None
        available_channels = _available_channels(checked_user) if checked_user else []
        if 'channel' in request.POST:
            channel = request.POST.get('channel')
            if checked_user and channel in available_channels:
                profile = checked_user.profile
                destination = checked_user.email if channel == OTP_CHANNEL_EMAIL else profile.phone
                code = _generate_otp()
                error = _deliver_otp(request, channel, destination, code)
                if not error:
                    otp = OtpCode.objects.create(purpose=OTP_PURPOSE_RESET, channel=channel, destination=destination,
                        code_hash=make_password(code), user=checked_user,
                        expires_at=timezone.now()+timedelta(seconds=settings.OTP_TTL_SECONDS))
                    log_action(request, 'otp_requested', actor=checked_user, result='ok', purpose=OTP_PURPOSE_RESET, channel=channel)
                    return redirect('password_reset_verify', token=otp.token)
            else:
                error = 'Choose one of the available options.'
        elif not available_channels:
            # Same message whether the account doesn't exist or has nothing verified yet —
            # never confirm which one via a different response.
            return render(request, 'password_reset_request.html', {'no_channels':True})
    channel_labels = dict(OTP_CHANNEL_CHOICES)
    return render(request, 'password_reset_request.html', {
        'username':username, 'available_channels_display':[(c, channel_labels[c]) for c in available_channels],
        'error':error, 'show_channels':bool(username),
    })

def password_reset_verify(request, token):
    otp = get_object_or_404(OtpCode, token=token, purpose=OTP_PURPOSE_RESET, consumed_at__isnull=True)
    expired = otp.expires_at < timezone.now()
    resend_error = None
    form = OtpSetPasswordForm(otp.user, request.POST or None) if not expired else None
    if request.method == 'POST' and 'resend' in request.POST:
        resend_error = _resend_otp(request, otp)
        expired = False
        form = OtpSetPasswordForm(otp.user)
    elif form and request.method == 'POST' and form.is_valid():
        check_error = _check_otp(otp, form.cleaned_data['code'])
        if check_error:
            form.add_error(None, check_error)
        else:
            otp.user.set_password(form.cleaned_data['new_password1'])
            otp.user.save()
            otp.consumed_at = timezone.now()
            otp.save(update_fields=['consumed_at'])
            log_action(request, 'password_reset_completed', actor=otp.user, result='ok')
            login(request, otp.user, backend='django.contrib.auth.backends.ModelBackend')
            return redirect('workspace')
    return render(request, 'password_reset_verify.html', {'form':form, 'expired':expired, 'resend_error':resend_error})

@login_required
@ensure_csrf_cookie
def workspace(request):
    return render(request,'workspace.html')

def home(request):
    """Signed-in users get the workspace; everyone else (including search and platform crawlers
    that verify who operates the site) gets a public page naming the business."""
    if request.user.is_authenticated:
        return workspace(request)
    return render(request,'landing.html')

@require_safe
def healthz(request):
    if request.method == 'HEAD':
        # Uptime monitors and our own keep-awake ping: only 'is the site up'. Asking the database every few
        # minutes would keep Neon awake all month and use up its free hours by the middle of it.
        return HttpResponse()
    checks = {}
    try:
        with db_connection.cursor() as cursor:
            cursor.execute('SELECT 1')
        checks['database'] = 'ok'
    except Exception:
        checks['database'] = 'error'
    total_shops = Shop.objects.count()
    active_workers = Connection.objects.filter(worker_heartbeat__gte=timezone.now()-timezone.timedelta(minutes=2)).count()
    checks['worker'] = 'ok' if total_shops == 0 or active_workers > 0 or inline.running() else 'no_active_worker'
    healthy = checks['database'] == 'ok'
    return JsonResponse({'status':'ok' if healthy else 'error','checks':checks}, status=200 if healthy else 503)

RECENT_MESSAGES = 100 # Per conversation; the inbox says so when it shows only the latest ones.
ORDER_FIELDS = ('id','name','item','total','status','payment_status','fulfillment_status','is_demo','checkout_url','delivery_address',
    'quantity','unit_price','delivery_fee','conversation_id','payment_method','payment_reference','attention','created_at','paid_at','reserved_until')

@require_GET
@conditional_page # The open workspace asks every few seconds; unchanged data costs the merchant no download.
@api
def state(request):
    shop = shop_for_user(request.user, min_role=ROLE_AGENT)
    contacts = []
    recent = Prefetch('messages', queryset=Message.objects.order_by('-id')[:RECENT_MESSAGES], to_attr='recent')
    for c in Conversation.objects.filter(shop=shop).prefetch_related(recent,'orders').order_by('id'):
        latest = max(c.orders.all(), key=lambda o:o.id, default=None)
        contacts.append({'id':c.id,'name':c.name,'phone':c.phone,'is_demo':c.is_demo,'preview':c.preview,'human':c.human,'attention':c.attention,'orderId':latest.id if latest else None,'last_at':c.recent[0].created_at if c.recent else None,'messages':[(m.direction,m.body,m.delivery_status,m.media_url) for m in reversed(c.recent)]})
    products = [{'id':p.id,'name':p.name,'price':p.price,'stock':p.stock,'is_demo':p.is_demo,'description':p.description,'image':p.image.url if p.image else '','gallery':[{'id':g.id,'url':g.image.url} for g in p.gallery.all()]} for p in Product.objects.filter(shop=shop).order_by('id').prefetch_related('gallery')]
    return JsonResponse({'role':role_for(request.user),'message_limit':RECENT_MESSAGES,'account_email':request.user.email,'business':{'name':shop.name,'city':shop.city,'language':shop.language,'delivery':shop.delivery},'products':products,'contacts':contacts,'orders':list(Order.objects.filter(shop=shop).order_by('-id').values(*ORDER_FIELDS, phone=F('conversation__phone')))})

@require_POST
@api
def account_email(request):
    email = request.payload.get('email','')
    if not isinstance(email,str) or len(email)>254:
        return JsonResponse({'error':'Enter a valid email address.'},status=400)
    email = email.strip()
    if email:
        try:
            validate_email(email)
        except ValidationError:
            return JsonResponse({'error':'Enter a valid email address.'},status=400)
    request.user.email = email
    request.user.save(update_fields=['email'])
    log_action(request,'account_email_updated')
    return JsonResponse({'ok':True})

@require_POST
@api
def add_product(request):
    shop = shop_for_user(request.user, min_role=ROLE_MANAGER)
    form = ProductForm(request.payload,request.FILES)
    if not form.is_valid():
        return JsonResponse({'error':'Check the product details.','fields':form.errors},status=400)
    product = form.save(commit=False)
    product.shop = shop
    product.save()
    log_action(request,'product_created',target=product,shop=shop,name=product.name)
    return JsonResponse({'id':product.id},status=201)

@require_POST
@api
@transaction.atomic
def update_product(request, product_id):
    shop = shop_for_user(request.user, min_role=ROLE_MANAGER)
    product = get_object_or_404(Product.objects.select_for_update(), id=product_id, shop=shop)
    before = {'price':product.price,'stock':product.stock}
    form = ProductEditForm(request.payload, instance=product)
    if not form.is_valid():
        return JsonResponse({'error':'Check the product details.','fields':form.errors},status=400)
    stock, seen = form.cleaned_data['stock'], form.cleaned_data['stock_seen']
    if stock != seen:
        if before['stock'] != seen:
            return JsonResponse({'error':f'Stock changed to {before["stock"]} while you were editing, because of a new or cancelled order. Check it and save again.','stock':before['stock']},status=409)
        product.stock = stock
    if form.cleaned_data['sell']:
        product.is_demo = False
    product.save(update_fields=['name','price','description','stock','is_demo'])
    log_action(request,'product_updated',target=product,shop=shop,before=before,after={'price':product.price,'stock':product.stock})
    return JsonResponse({'ok':True})

@require_POST
@api
@transaction.atomic
def delete_product(request, product_id):
    shop = shop_for_user(request.user, min_role=ROLE_MANAGER)
    product = get_object_or_404(Product.objects.select_for_update(), id=product_id, shop=shop)
    waiting = product.order_set.filter(is_demo=False, payment_status__in=(Order.PAYMENT_PENDING,Order.PAYMENT_PAID)).filter(
        Q(fulfillment_status=Order.FULFILLMENT_UNFULFILLED)|Q(fulfillment_status=Order.FULFILLMENT_READY)).count()
    if waiting:
        return JsonResponse({'error':f'{waiting} open order(s) still need this product. Finish or cancel them first, or set the stock to 0 to stop selling it.'},status=409)
    log_action(request,'product_deleted',target=product,shop=shop,name=product.name)
    product.delete()
    return JsonResponse({'ok':True})

@require_POST
@api
def save_settings(request):
    shop = shop_for_user(request.user, min_role=ROLE_MANAGER)
    form = ShopForm(request.payload,instance=shop)
    if not form.is_valid():
        return JsonResponse({'error':'Check your shop details.','fields':form.errors},status=400)
    form.save()
    log_action(request,'shop_settings_updated',shop=shop)
    return JsonResponse({'ok':True})

@require_POST
@api
@transaction.atomic
def conversation_action(request,contact_id,action):
    shop = shop_for_user(request.user, min_role=ROLE_AGENT)
    c = get_object_or_404(Conversation.objects.select_for_update(of=('self',)).select_related('shop','product'),id=contact_id,shop=shop)
    if not c.is_demo and action not in ('handover','handled'):
        return JsonResponse({'error':'Use the live message and checkout controls for this customer.'},status=400)
    if action == 'handover':
        desired = request.payload.get('human')
        if not isinstance(desired,bool):
            return JsonResponse({'error':'Specify human as true or false.'},status=400)
        c.human = desired
        if desired:
            c.quote = {}
        c.attention = ''
        c.save(update_fields=['human','quote','attention'])
    elif action == 'handled':
        c.attention = ''
        c.save(update_fields=['attention'])
    elif action == 'reply':
        body = ('Habari, mimi ni mhudumu wa duka. Nitakusaidia kukamilisha oda yako.' if c.human else f'Ndiyo, tunafika Sinza! Gharama ya usafirishaji ni TZS {c.shop.delivery:,}. Tafadhali tuma eneo lako la kufikishiwa.')
        Message.objects.create(conversation=c,direction='out',body=body)
    elif action == 'order':
        if Order.objects.filter(conversation=c).exists():
            return JsonResponse({'ok':True,'detail':'Order already exists.'})
        if not c.product or c.product.shop_id != c.shop_id:
            return JsonResponse({'error':'No product is available for this conversation.'},status=400)
        if not Product.objects.filter(id=c.product_id,shop=c.shop,stock__gt=0).update(stock=F('stock')-1):
            return JsonResponse({'error':'This product is out of stock.'},status=409)
        order = Order.objects.create(shop=c.shop,conversation=c,product=c.product,name=c.name,item=c.product.name,unit_price=c.product.price,delivery_fee=c.shop.delivery,total=c.product.price+c.shop.delivery)
        Message.objects.create(conversation=c,direction='out',body=f'Sample order #{order.id}: {order.item}, including delivery: TZS {order.total:,}. Live checkout requires a connected payment provider.')
    elif action == 'payment':
        order = Order.objects.filter(conversation=c,shop=c.shop,is_demo=True).first()
        if not order:
            return JsonResponse({'error':'Create a sample order first.'},status=400)
        if order.mark_paid():
            Message.objects.create(conversation=c,direction='out',body=f'Demo payment confirmed for order #{order.id}. No money was collected.')
    else:
        return JsonResponse({'error':'Unknown action.'},status=404)
    return JsonResponse({'ok':True})
