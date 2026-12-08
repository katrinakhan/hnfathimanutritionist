import os
import re
import secrets
import smtplib
import traceback
from datetime import timedelta
from email.message import EmailMessage
from urllib.parse import quote

import stripe
from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from articles import all_articles, get_article
from courses import all_courses, get_course

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-change-me")
app.permanent_session_lifetime = timedelta(days=365)
# Secure cookies only in production (HTTPS). Local HTTP needs this off.
_is_production = bool(os.environ.get("PUBLIC_BASE_URL") or os.environ.get("RENDER"))
app.config["SESSION_COOKIE_SECURE"] = _is_production
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

stripe.api_key = os.environ.get("STRIPE_SECRET_KEY", "")
PREVIEW_SECRET = os.environ.get("PREVIEW_SECRET", "").strip()
ACCESS_MAX_AGE = 60 * 60 * 24 * 365  # 1 year


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.secret_key, salt="course-access")


def grant_course_access(course_id: str) -> None:
    session.permanent = True
    owned = list(session.get("owned_courses", []))
    if course_id not in owned:
        owned.append(course_id)
        session["owned_courses"] = owned


def grant_all_course_access() -> None:
    for course in all_courses():
        grant_course_access(course["id"])


def preview_key_is_valid(key: str | None) -> bool:
    if not PREVIEW_SECRET or not key:
        return False
    return secrets.compare_digest(key, PREVIEW_SECRET)


def has_course_access(course_id: str) -> bool:
    return course_id in session.get("owned_courses", [])


def make_access_token(course_id: str) -> str:
    return _serializer().dumps({"course_id": course_id})


def verify_access_token(token: str, course_id: str) -> bool:
    try:
        data = _serializer().loads(token, max_age=ACCESS_MAX_AGE)
        return data.get("course_id") == course_id
    except (BadSignature, SignatureExpired):
        return False


def course_email_configured() -> bool:
    return bool(
        os.environ.get("SMTP_HOST")
        and os.environ.get("SMTP_USER")
        and os.environ.get("SMTP_PASSWORD")
    )


def buyer_email_from_session(session_data: dict) -> str:
    details = session_data.get("customer_details") or {}
    if not isinstance(details, dict):
        details = _as_dict(details)
    return (details.get("email") or session_data.get("customer_email") or "").strip()


def course_watch_url(course_id: str, access_token: str) -> str:
    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    if not base and os.environ.get("RENDER"):
        base = "https://fathimawellness.com"
    if not base:
        base = request.url_root.rstrip("/")
    return f"{base}/my-courses/{course_id}?access={quote(access_token, safe='')}"


def send_course_email(to_email: str, course: dict, watch_url: str, already_paid: bool = False) -> bool:
    """Email the lesson link. A failed send must not block the purchase."""
    if not course_email_configured() or not to_email:
        return False
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT") or "587")
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    sender = (os.environ.get("MAIL_FROM") or user).strip()
    lesson_lines = "\n".join(
        f"- {lesson.get('title')}" for lesson in (course.get("lessons") or [])
    )
    if already_paid:
        opening = (
            f"You already paid for {course['title']}. "
            "This email keeps your lesson link, so you do not have to look for the old page.\n\n"
        )
    else:
        opening = f"Your {course['title']} is ready.\n\n"
    body = (
        f"{opening}"
        "Open your lessons with this link. It keeps working for a year:\n"
        f"{watch_url}\n\n"
        f"{lesson_lines}\n\n"
        "The written guide for each day is on that same page.\n\n"
        "HN Fathima\n"
        "https://fathimawellness.com\n"
    )
    message = EmailMessage()
    message["From"] = f"HN Fathima <{sender}>"
    message["To"] = to_email
    message["Subject"] = f"Your {course['title']} lessons"
    message.set_content(body)
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20) as smtp:
                smtp.login(user, password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=20) as smtp:
                smtp.ehlo()
                smtp.starttls()
                smtp.ehlo()
                smtp.login(user, password)
                smtp.send_message(message)
    except Exception:
        app.logger.error("course email failed:\n%s", traceback.format_exc())
        return False
    return True


def _access_email_already_sent(session_data: dict) -> bool:
    metadata = session_data.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = _as_dict(metadata)
    return metadata.get("access_email_sent") == "1"


def _mark_access_email_sent(session_data: dict, course_id: str) -> None:
    metadata = {"course_id": course_id, "access_email_sent": "1"}
    session_id = session_data.get("id") or ""
    if str(session_id).startswith("cs_"):
        stripe.checkout.Session.modify(session_id, metadata=metadata)
        return
    payment_intent = session_data.get("payment_intent")
    if isinstance(payment_intent, dict):
        payment_intent = payment_intent.get("id")
    if payment_intent:
        stripe.PaymentIntent.modify(payment_intent, metadata=metadata)


def public_base_url() -> str:
    configured = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    if configured:
        return configured
    return request.url_root.rstrip("/")


def _as_dict(obj) -> dict:
    """Stripe's current library is not a dict and has no .get()."""
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, dict):
            return data
    return {}


def _checkout_session_for_reference(reference: str):
    """Accept a Checkout Session id (cs_) or the Payment ID shown in Stripe (pi_)."""
    if reference.startswith("pi_"):
        found = stripe.checkout.Session.list(payment_intent=reference, limit=1)
        sessions = _as_dict(found).get("data") or []
        if not sessions:
            return None
        session_id = _as_dict(sessions[0]).get("id")
        if not session_id:
            return None
        return stripe.checkout.Session.retrieve(session_id)
    return stripe.checkout.Session.retrieve(reference)


def _payment_is_complete(session_data: dict) -> bool:
    # Checkout redirects here only after the customer finishes paying.
    # An authorised card can be "complete" before the status reads "paid".
    return session_data.get("status") == "complete" or session_data.get("payment_status") in (
        "paid",
        "no_payment_required",
    )


def _payment_reference(raw: str) -> str:
    """Pull a Payment ID or Checkout Session ID out of a pasted link."""
    text = (raw or "").strip()
    found = re.search(r"((?:pi|cs)_[A-Za-z0-9]+)", text)
    return found.group(1) if found else text


def _course_price_matches(course: dict, amount, currency: str) -> bool:
    """True for the current price, an older price, or a discounted price."""
    if amount is None:
        return False
    try:
        paid = int(amount)
    except (TypeError, ValueError):
        return False
    if (course.get("currency") or "usd").lower() != (currency or "usd").lower():
        return False
    list_price = int(course.get("price_cents") or 0)
    accepted = {list_price}
    for extra in course.get("legacy_price_cents") or []:
        accepted.add(int(extra))
    discount = course.get("discount_amount_cents") or 0
    if discount:
        accepted.add(list_price - int(discount))
    return paid in accepted


def _course_for_amount(amount, currency: str):
    for course in all_courses():
        if _course_price_matches(course, amount, currency):
            return course
    return None


def _course_for_paid_intent(reference: str):
    """Match a succeeded Payment ID to a course when the checkout session is missing."""
    try:
        intent = _as_dict(stripe.PaymentIntent.retrieve(reference))
    except Exception:
        app.logger.error("payment intent lookup failed:\n%s", traceback.format_exc())
        return None
    if intent.get("status") not in ("succeeded", "requires_capture", "processing"):
        return None
    metadata = intent.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = _as_dict(metadata)
    course_id = metadata.get("course_id")
    if course_id:
        course = get_course(course_id)
        if course:
            return course
    amount = intent.get("amount_received") or intent.get("amount")
    currency = (intent.get("currency") or "usd").lower()
    return _course_for_amount(amount, currency)


def _session_course_id(checkout_session) -> str | None:
    data = _as_dict(checkout_session)
    metadata = data.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = _as_dict(metadata)
    course_id = metadata.get("course_id") or data.get("client_reference_id")
    return course_id or None


def _stripe_error_message(exc: Exception) -> str:
    return getattr(exc, "user_message", None) or str(exc)


def ensure_course_promo(course: dict) -> None:
    """Create Stripe coupon + promotion code for a course if configured."""
    code = course.get("discount_code")
    percent = course.get("discount_percent")
    amount_off = course.get("discount_amount_cents")
    if not code or not stripe.api_key or not (percent or amount_off):
        return

    if amount_off:
        coupon_id = f"coupon_{course['id']}_{amount_off}off".replace("-", "_")[:40]
        coupon_args = {
            "id": coupon_id,
            "amount_off": int(amount_off),
            "currency": course.get("currency") or "usd",
            "duration": "once",
            "name": f"${amount_off / 100:.0f} off {course['title']}"[:40],
            "metadata": {"course_id": course["id"]},
        }
    else:
        coupon_id = f"coupon_{course['id']}_{percent}off".replace("-", "_")[:40]
        coupon_args = {
            "id": coupon_id,
            "percent_off": percent,
            "duration": "once",
            "name": f"{percent}% off {course['title']}"[:40],
            "metadata": {"course_id": course["id"]},
        }
    try:
        stripe.Coupon.retrieve(coupon_id)
    except stripe.InvalidRequestError:
        stripe.Coupon.create(**coupon_args)

    existing = stripe.PromotionCode.list(code=code, limit=1)
    if not existing.data:
        # Newer Stripe API: coupon goes under promotion{}, not top-level coupon=
        stripe.PromotionCode.create(
            promotion={"type": "coupon", "coupon": coupon_id},
            code=code,
            metadata={"course_id": course["id"]},
        )


@app.route("/")
def index():
    return render_template("index.html", courses=all_courses(), articles=all_articles())


@app.route("/robots.txt")
def robots_txt():
    base = public_base_url()
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /preview\n"
        "Disallow: /my-courses\n"
        "Disallow: /shop/success\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(body, mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    base = public_base_url()
    paths = (
        ["/", "/shop", "/guides"]
        + [f"/shop/{course['id']}" for course in all_courses()]
        + [f"/guides/{article['slug']}" for article in all_articles()]
    )
    urls = "\n".join(f"  <url><loc>{base}{path}</loc></url>" for path in paths)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}\n"
        "</urlset>\n"
    )
    return Response(xml, mimetype="application/xml")


@app.route("/guides")
def guides():
    return render_template("guides.html", articles=all_articles())


@app.route("/guides/<slug>")
def guide_detail(slug):
    article = get_article(slug)
    if not article:
        abort(404)
    course = get_course(article["course_id"]) if article.get("course_id") else None
    return render_template("guide.html", article=article, course=course)


@app.route("/shop")
def shop():
    return render_template("shop.html", courses=all_courses())


@app.route("/shop/<course_id>")
def course_detail(course_id):
    course = get_course(course_id)
    if not course:
        abort(404)
    owned = has_course_access(course_id)
    return render_template(
        "course_detail.html",
        course=course,
        owned=owned,
        email_lessons=course_email_configured(),
    )


@app.route("/shop/<course_id>/checkout", methods=["POST"])
def create_checkout(course_id):
    course = get_course(course_id)
    if not course:
        abort(404)

    if has_course_access(course_id):
        return redirect(url_for("watch_course", course_id=course_id))

    if not stripe.api_key:
        flash(
            "Stripe is not configured yet. Add STRIPE_SECRET_KEY in Render Environment.",
            "error",
        )
        return redirect(url_for("course_detail", course_id=course_id))

    base = public_base_url()
    try:
        if course.get("discount_code"):
            try:
                ensure_course_promo(course)
            except Exception:
                app.logger.exception("Could not ensure Stripe promo code; checkout continues")

        session_params = {
            "mode": "payment",
            "client_reference_id": course_id,
            "line_items": [
                {
                    "price_data": {
                        "currency": course["currency"],
                        "unit_amount": course["price_cents"],
                        "product_data": {
                            "name": course["title"],
                            "description": course["short_description"][:400],
                        },
                    },
                    "quantity": 1,
                }
            ],
            "success_url": (
                f"{base}{url_for('checkout_success')}?session_id={{CHECKOUT_SESSION_ID}}"
            ),
            "cancel_url": f"{base}{url_for('course_detail', course_id=course_id)}",
            "metadata": {"course_id": course_id},
            "payment_intent_data": {"metadata": {"course_id": course_id}},
        }
        if course.get("discount_code"):
            session_params["allow_promotion_codes"] = True

        checkout_session = stripe.checkout.Session.create(**session_params)
    except Exception as exc:
        app.logger.exception("Stripe checkout create failed")
        flash(f"Checkout could not be started: {_stripe_error_message(exc)}", "error")
        return redirect(url_for("course_detail", course_id=course_id))

    return redirect(checkout_session.url, code=303)


def _purchase_for_analytics(course, session_data, session_id):
    """Amount actually paid, so Google Analytics can show the sale."""
    amount = session_data.get("amount_total")
    if amount is None:
        amount = session_data.get("amount_received")
    if amount is None:
        amount = session_data.get("amount")
    if amount is None:
        amount = course.get("price_cents") or 0
    currency = session_data.get("currency") or course.get("currency") or "usd"
    return {
        "transaction_id": session_id,
        "value": round(int(amount) / 100, 2),
        "currency": str(currency).upper(),
        "item_id": course["id"],
        "item_name": course["title"],
    }


@app.route("/shop/success")
def checkout_success():
    session_id = _payment_reference(request.args.get("session_id") or "")
    if not session_id or not stripe.api_key:
        flash("Missing payment confirmation.", "error")
        return redirect(url_for("shop"))

    checkout_session = None
    try:
        checkout_session = _checkout_session_for_reference(session_id)
    except Exception:
        app.logger.error("checkout session lookup failed:\n%s", traceback.format_exc())

    try:
        session_data = _as_dict(checkout_session)
        course = None
        if checkout_session is not None and _payment_is_complete(session_data):
            course_id = _session_course_id(checkout_session)
            course = get_course(course_id) if course_id else None
            if course is None:
                course = _course_for_amount(
                    session_data.get("amount_total"),
                    session_data.get("currency") or "usd",
                )
        if course is None and session_id.startswith("pi_"):
            course = _course_for_paid_intent(session_id)
        if course is None:
            flash("Payment is not complete yet. If you were charged, contact support.", "error")
            return redirect(url_for("shop"))

        grant_course_access(course["id"])
        access_token = make_access_token(course["id"])
        buyer_email = buyer_email_from_session(session_data)
        email_lessons = course_email_configured()
        emailed = _access_email_already_sent(session_data)
        if email_lessons and buyer_email and not emailed:
            watch_url = course_watch_url(course["id"], access_token)
            emailed = send_course_email(buyer_email, course, watch_url)
            if emailed:
                try:
                    _mark_access_email_sent(session_data, course["id"])
                except Exception:
                    app.logger.error("could not mark course email sent:\n%s", traceback.format_exc())
        try:
            purchase = _purchase_for_analytics(course, session_data, session_id)
        except Exception:
            app.logger.error("purchase analytics failed:\n%s", traceback.format_exc())
            purchase = None
        return render_template(
            "checkout_success.html",
            course=course,
            access_token=access_token,
            purchase=purchase,
            buyer_email=buyer_email,
            emailed=emailed,
            email_lessons=email_lessons,
        )
    except Exception as exc:
        app.logger.error("checkout_success failed:\n%s", traceback.format_exc())
        flash(
            "Payment may have succeeded, but unlocking the course failed. "
            "Please contact support with your email/receipt.",
            "error",
        )
        return redirect(url_for("shop"))


@app.route("/preview")
def preview_all_courses():
    """Private owner unlock — set PREVIEW_SECRET in Render Environment."""
    if not preview_key_is_valid(request.args.get("key")):
        abort(404)
    grant_all_course_access()
    flash("Preview unlocked for all courses on this browser.", "message")
    return redirect(url_for("shop"))


@app.route("/preview/<course_id>")
def preview_course(course_id):
    course = get_course(course_id)
    if not course:
        abort(404)
    if not preview_key_is_valid(request.args.get("key")):
        abort(404)
    grant_course_access(course_id)
    return redirect(url_for("watch_course", course_id=course_id))


def group_course_sections(course: dict) -> list[dict]:
    """Group lessons/resources by section name for the watch page."""
    sections: dict[str, dict] = {}
    order: list[str] = []

    for lesson in course.get("lessons") or []:
        name = lesson.get("duration") or "Course"
        if name not in sections:
            sections[name] = {"name": name, "lessons": [], "resources": []}
            order.append(name)
        sections[name]["lessons"].append(lesson)

    for resource in course.get("resources") or []:
        name = resource.get("section") or "Course"
        if name not in sections:
            sections[name] = {"name": name, "lessons": [], "resources": []}
            order.append(name)
        sections[name]["resources"].append(resource)

    return [sections[name] for name in order]


@app.route("/my-courses/<course_id>")
def watch_course(course_id):
    course = get_course(course_id)
    if not course:
        abort(404)

    if preview_key_is_valid(request.args.get("preview")):
        grant_course_access(course_id)

    token = request.args.get("access")
    if token and verify_access_token(token, course_id):
        grant_course_access(course_id)

    if not has_course_access(course_id):
        flash("Please purchase this course to watch the lessons.", "error")
        return redirect(url_for("course_detail", course_id=course_id))

    return render_template(
        "watch_course.html",
        course=course,
        sections=group_course_sections(course),
    )


def _session_metadata(session_data: dict) -> dict:
    metadata = session_data.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = _as_dict(metadata)
    return metadata


def _is_gut_purchase(session_data: dict) -> bool:
    metadata = _session_metadata(session_data)
    course_id = metadata.get("course_id") or session_data.get("client_reference_id")
    if course_id:
        return course_id == "3-day-gut-health"
    amount = session_data.get("amount_total")
    currency = (session_data.get("currency") or "").lower()
    try:
        paid = int(amount)
    except (TypeError, ValueError):
        return False
    return currency == "usd" and paid in (600, 900)


def email_existing_gut_buyers() -> tuple[int, int]:
    """Send the lesson link to people who already paid for the gut course."""
    course = get_course("3-day-gut-health")
    if course is None or not stripe.api_key or not course_email_configured():
        return (0, 0)
    sent = 0
    already = 0
    seen: set[str] = set()
    starting_after = None
    while True:
        kwargs = {"limit": 100, "status": "complete"}
        if starting_after:
            kwargs["starting_after"] = starting_after
        page = _as_dict(stripe.checkout.Session.list(**kwargs))
        data = page.get("data") or []
        if not data:
            break
        for raw in data:
            session_data = _as_dict(raw)
            if session_data.get("payment_status") not in ("paid", "no_payment_required"):
                continue
            if not _is_gut_purchase(session_data):
                continue
            email = buyer_email_from_session(session_data)
            if not email:
                continue
            key = email.lower()
            if _access_email_already_sent(session_data) or key in seen:
                already += 1
                seen.add(key)
                continue
            token = make_access_token(course["id"])
            watch_url = course_watch_url(course["id"], token)
            if not send_course_email(email, course, watch_url, already_paid=True):
                continue
            try:
                _mark_access_email_sent(session_data, course["id"])
            except Exception:
                app.logger.error("could not mark past gut email sent:\n%s", traceback.format_exc())
            seen.add(key)
            sent += 1
        if not page.get("has_more"):
            break
        starting_after = _as_dict(data[-1]).get("id")
    app.logger.info("Past gut lesson emails: %s sent, %s already had one", sent, already)
    return (sent, already)


if os.environ.get("RENDER") and course_email_configured() and stripe.api_key:
    try:
        email_existing_gut_buyers()
    except Exception:
        app.logger.error("past gut buyer email failed:\n%s", traceback.format_exc())


if __name__ == "__main__":
    app.config["SESSION_COOKIE_SECURE"] = False
    app.run(debug=True, host="127.0.0.1", port=5001)
