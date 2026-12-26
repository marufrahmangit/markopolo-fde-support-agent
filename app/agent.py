"""Orchestration of one incoming event, and the rules used when no LLM is available."""
import hashlib
import os
import re
import time

from psycopg.types.json import Jsonb

from app import audit, db
from app.actions import UNHEARD, decide
from app.policies import current_policy
from app.spoken_ids import BANGLA_DIGITS, normalise

BANGLISH_WORDS = {"amar", "ami", "taka", "ferot", "korbo", "chai", "ki", "kobe", "er", "ta",
                  "hobe", "ache", "apni", "apnar", "koto", "din", "korte", "kothay", "keno", "na",
                  "dite", "nite", "pathan", "bolen", "kivabe", "ekhon"}

_CANCEL = r"\b(cancel|batil)\b|বাতিল|ক্যান্সেল|ক্যানসেল"
_NEGATED_CANCEL = (
    r"\b(don'?t|do not|not|never|no need to)\s+(want to\s+|want you to\s+|need to\s+)?cancel\b"
    r"|\b(cancel|batil)(\s+\w+){0,2}\s+na\b"
    r"|(cancel|batil|বাতিল|ক্যান্সেল|ক্যানসেল)[^.,!?।]{0,20}\sনা(?![\u0980-\u09FF])"
)
# asking whether one can cancel is not asking us to cancel
_CANCEL_QUESTION = (
    r"\b(can i|can we|could i|how to|how do i|how can i)\s+cancel\b"
    r"|\b(cancel|batil)\s+(kora|korte)\s+(jabe|jay|parbo)\b"
    r"|(cancel|বাতিল|ক্যান্সেল|ক্যানসেল)\s*করা\s*যা"
)
# checked in this order; the first match wins
_INTENTS = (
    ("human", r"\b(human|real person|agent|representative|talk to (a )?(person|someone)|manush)\b"
              r"|মানুষ|প্রতিনিধি"),
    ("address_change", r"\b(address|thikana)\b|ঠিকানা|অ্যাড্রেস|এড্রেস"),
    ("policy_question", _CANCEL_QUESTION),
    ("cancel", _CANCEL),
    ("refund_request", r"\b(refund|money back|ferot|pherot)\b|ফেরত|রিফান্ড"),
    ("return_question", r"\b(return|exchange)\b|রিটার্ন"),
    ("policy_question", r"\b(warranty|guarantee|policy|delivery (time|charge))\b|ারেন্টি|পলিসি"),
    ("order_status", r"\b(status|where is|where's|track|tracking|when will|kobe|kothay|asbe|"
                     r"delivery|delivered)\b|\bwhat\b[^.?!]{0,20}\bordered\b|\bwhat did \w+ order\b"
                     r"|কবে|কোথা|স্ট্যাটাস|অবস্থা"),
)


def has_bangla(text):
    return bool(re.search(r"[\u0980-\u09FF]", text))


def detect_language(text):
    if has_bangla(text):
        return "bn"
    words = set(re.findall(r"[a-z]+", text.lower()))
    # one word is not enough: an English message may well say "taka"
    return "banglish" if len(words & BANGLISH_WORDS) >= 2 else "en"


def order_ids(text):
    """Every ORD-1234 written in the text, in order."""
    found = re.findall(r"(?<![a-z])ord-[0-9]{4}(?![0-9])", text.translate(BANGLA_DIGITS), re.I)
    return [order_id.upper() for order_id in found]


def _plain(text):
    return text.replace("’", "'").lower()


def blocks_cancel(text):
    """True if the message says not to cancel, or only asks whether it can."""
    text = _plain(text)
    return bool(re.search(_NEGATED_CANCEL, text) or re.search(_CANCEL_QUESTION, text))


def address_from_rules(text):
    """The address after "address:", "address ... to" or "thikana", or None."""
    found = re.search(r"(?:address|thikana|ঠিকানা|অ্যাড্রেস|এড্রেস)\s*:\s*(.+)", text, re.I | re.S)
    if found:  # the form our templates ask for
        return found.group(1).strip()
    found = re.search(r"\baddress\b.*?\bto\b(.+)|\bthikana\b(.+)", text, re.I | re.S)
    if not found:
        return None
    address = (found.group(1) or found.group(2)).strip()[:200].strip()
    # without a house or road number it may be any words ("thikana change korte chai"): ask instead
    numbered = re.search(r"\d", re.sub(r"ord-\d+", "", address.translate(BANGLA_DIGITS), flags=re.I))
    return address if numbered else None


def rules_intent(text):
    """(intent, order_id or None) from keywords only."""
    order_id = next(iter(order_ids(text)), None)
    text = _plain(text)
    negated = re.search(_NEGATED_CANCEL, text)
    for intent, pattern in _INTENTS:
        if intent == "cancel" and negated:
            continue
        if re.search(pattern, text):
            return intent, order_id
    return "other", order_id


# --- replies when no LLM writes them ---

LANGUAGES = ("en", "banglish", "bn")


def _t(en, banglish, bn):
    return {"en": en, "banglish": banglish, "bn": bn}


OFFER = _t(
    'Reply "human" and a team member will help you.',
    '"human" likhe pathan, amader team er ekjon apnake help korbe.',
    '"মানুষ" লিখে পাঠান, আমাদের দলের একজন আপনাকে সাহায্য করবেন।',
)
STATUS = {
    "placed": _t("placed", "order neoa hoyeche", "অর্ডার নেওয়া হয়েছে"),
    "packed": _t("packed", "pack kora hoyeche", "প্যাক করা হয়েছে"),
    "shipped": _t("shipped", "pathano hoyeche", "পাঠানো হয়েছে"),
    "delivered": _t("delivered", "delivery hoyeche", "ডেলিভারি হয়েছে"),
    "cancelled": _t("cancelled", "cancel kora hoyeche", "বাতিল করা হয়েছে"),
    "unknown": _t("not confirmed yet", "ekhono confirm na", "এখনো নিশ্চিত নয়"),
}
REASONS = {
    "status": _t("Its status is: {status}.", "Order er status: {status}.",
                 "অর্ডারের অবস্থা: {status}।"),
    "payment": _t("{payment} orders cannot be cancelled here.",
                  "{payment} order ekhane cancel kora jay na.",
                  "{payment} অর্ডার এখানে বাতিল করা যায় না।"),
    "needs_review": _t("Its details have to be checked first.",
                       "Age order er tothyo check korte hobe.",
                       "আগে অর্ডারের তথ্য যাচাই করতে হবে।"),
    "no_rule": _t("A team member has to handle this.", "Eta amader team er ekjon dekhben.",
                  "এটি আমাদের দলের একজন দেখবেন।"),
}
REFUNDS = {
    "none": _t("You have nothing to pay.", "Apnake kono taka dite hobe na.",
               "আপনাকে কোনো টাকা দিতে হবে না।"),
    "approved_auto": _t(
        "Your refund of BDT {total_bdt} is approved and will be sent to your {payment} payment.",
        "Apnar BDT {total_bdt} refund approve hoyeche, {payment} e ferot jabe.",
        "আপনার BDT {total_bdt} রিফান্ড অনুমোদিত হয়েছে, {payment}-এ ফেরত যাবে।"),
    "pending_approval": _t(
        "A team member will review your refund of BDT {total_bdt}.",
        "Amader team er ekjon apnar BDT {total_bdt} refund ta check korben.",
        "আমাদের দলের একজন আপনার BDT {total_bdt} রিফান্ডটি যাচাই করবেন।"),
    "already_requested": _t(
        "Your earlier refund request is still being handled.",
        "Apnar ager refund request ta dekha hocche.",
        "আপনার আগের রিফান্ড অনুরোধটি দেখা হচ্ছে।"),
}
PHOTO = _t("Please send a photo of the item.", "Product er ekta photo pathan.",
           "অনুগ্রহ করে পণ্যের একটি ছবি পাঠান।")
RETURNS = _t("Returns are accepted within {return_days} days of delivery.",
             "Delivery er {return_days} diner moddhe return kora jabe.",
             "ডেলিভারির {return_days} দিনের মধ্যে রিটার্ন করা যাবে।")
SALE_RETURNS = _t("For sale items ({items}) it is {sale_return_days} days.",
                  "Sale item ({items}) er jonno {sale_return_days} din.",
                  "সেল পণ্যের ({items}) জন্য {sale_return_days} দিন।")
SEALED = _t("The box must be sealed, unless the item arrived dead.",
            "Box sealed thakte hobe, product nosto obosthay na ashle.",
            "বক্স সিল করা থাকতে হবে, যদি না পণ্যটি অচল অবস্থায় পৌঁছায়।")
NO_RETURNS = _t("These items cannot be returned.", "Ei product return kora jay na.",
                "এই পণ্য রিটার্ন করা যায় না।")
DAMAGED = _t(
    "Damaged items can be refunded if reported within {damaged_report_hours} hours.",
    "Nosto product {damaged_report_hours} ghontar moddhe janale refund paoa jabe.",
    "নষ্ট পণ্যের কথা {damaged_report_hours} ঘণ্টার মধ্যে জানালে রিফান্ড পাওয়া যাবে।")

REPLIES = {
    "order_status": _t("Order {order_id} ({item}, BDT {total_bdt}): {status}.",
                       "Order {order_id} ({item}, BDT {total_bdt}): {status}.",
                       "অর্ডার {order_id} ({item}, BDT {total_bdt}): {status}।"),
    # the number the customer typed is not repeated: it may be somebody else's order
    "order_not_found": _t(
        "We could not find that order for this phone number. Please check the order number.",
        "Ei phone number e oi order ta pai nai. Order number ta check korun.",
        "এই ফোন নম্বরে সেই অর্ডারটি পাওয়া যায়নি। অর্ডার নম্বরটি দেখে নিন।"),
    "ask_which_order": _t(
        "Which order do you mean? Please send the order number: {orders}",
        "Kon order er kotha bolchen? Order number ta pathan: {orders}",
        "কোন অর্ডারের কথা বলছেন? অর্ডার নম্বরটি পাঠান: {orders}"),
    "no_orders": _t("We could not find any order for this phone number.",
                    "Ei phone number e kono order pai nai.",
                    "এই ফোন নম্বরে কোনো অর্ডার পাওয়া যায়নি।"),
    "cancelled": _t("Order {order_id} is cancelled.", "Order {order_id} cancel kora hoyeche.",
                    "অর্ডার {order_id} বাতিল করা হয়েছে।"),
    "cancel_not_allowed": _t("We cannot cancel order {order_id} here.",
                             "Order {order_id} ekhane cancel kora jacche na.",
                             "অর্ডার {order_id} এখানে বাতিল করা যাচ্ছে না।"),
    "address_changed": _t("The delivery address of order {order_id} is now: {address}",
                          "Order {order_id} er notun thikana: {address}",
                          "অর্ডার {order_id} এর নতুন ঠিকানা: {address}"),
    "ask_address": _t(
        'Please write "address:" and the full new address for order {order_id}.',
        '"address:" likhe order {order_id} er puro notun thikana pathan.',
        '"ঠিকানা:" লিখে অর্ডার {order_id} এর সম্পূর্ণ নতুন ঠিকানা পাঠান।'),
    "address_not_allowed": _t("We cannot change the address of order {order_id} here.",
                              "Order {order_id} er thikana ekhane change kora jacche na.",
                              "অর্ডার {order_id} এর ঠিকানা এখানে বদলানো যাচ্ছে না।"),
    "refund_pending_approval": _t(
        "We noted your refund request for order {order_id} (BDT {total_bdt}). "
        "A team member will review your refund.",
        "Order {order_id} (BDT {total_bdt}) er refund request neoa hoyeche. "
        "Amader team er ekjon apnar refund ta check korben.",
        "অর্ডার {order_id} (BDT {total_bdt}) এর রিফান্ড অনুরোধ নেওয়া হয়েছে। "
        "আমাদের দলের একজন আপনার রিফান্ডটি যাচাই করবেন।"),
    "refund_already_requested": _t(
        "A refund for order {order_id} was already requested, so we did not make a second one.",
        "Order {order_id} er refund age-i request kora hoyeche, tai notun kore kora hoy nai.",
        "অর্ডার {order_id} এর রিফান্ড আগেই অনুরোধ করা হয়েছে, তাই নতুন করে করা হয়নি।"),
    "handed_over": _t("We passed your chat to a team member. They will reply to you here.",
                      "Apnar chat amader team er ekjon ke deoa hoyeche. Uni ekhane reply diben.",
                      "আপনার চ্যাট আমাদের দলের একজনকে দেওয়া হয়েছে। তিনি এখানে উত্তর দেবেন।"),
    "stale_not_acted": _t(
        "We already handled a newer message from you, so we did nothing for this older one.",
        "Apnar porer message age-i dekha hoyeche, tai ei purono message e kichu kora hoy nai.",
        "আপনার পরের বার্তাটি আগেই দেখা হয়েছে, তাই এই পুরনো বার্তায় কিছু করা হয়নি।"),
    "nothing_paid": _t(
        "Order {order_id} is cash on delivery and you have not paid for it, "
        "so there is nothing to refund.",
        "Order {order_id} cash on delivery, apni ekhono taka den nai, tai refund er kichu nai.",
        "অর্ডার {order_id} ক্যাশ অন ডেলিভারি, আপনি এখনো টাকা দেননি, তাই রিফান্ডের কিছু নেই।"),
    "voice_not_understood": _t(
        "Sorry, we could not make out your voice note. Please type your message.",
        "Dukkhito, apnar voice note ta bujhte pari nai. Message ta likhe pathan.",
        "দুঃখিত, আপনার ভয়েস নোটটি বোঝা যায়নি। অনুগ্রহ করে বার্তাটি লিখে পাঠান।"),
    "photo_received": _t(
        "We received your photo; a team member will review your refund.",
        "Apnar photo peyechi; amader team er ekjon apnar refund ta check korben.",
        "আমরা আপনার ছবি পেয়েছি; আমাদের দলের একজন আপনার রিফান্ডটি যাচাই করবেন।"),
    "photo_not_used": _t(
        "We use photos only for refund claims, so we did not keep this one and did nothing else. "
        "Please send other requests without a photo.",
        "Photo shudhu refund claim er jonno nei, tai eta rakha hoy nai, ar kichu kora hoy nai. "
        "Onno kichu lagle photo chara message pathan.",
        "ছবি শুধু রিফান্ড দাবির জন্য নেওয়া হয়, তাই এটি রাখা হয়নি এবং আর কিছু করা হয়নি। "
        "অন্য কিছুর জন্য ছবি ছাড়া বার্তা পাঠান।"),
    "working_on_it": _t("We are working on your message.", "Apnar message niye kaj cholche.",
                        "আপনার বার্তাটি নিয়ে কাজ চলছে।"),
    "answer_from_policy": _t(
        "We can help with order status, cancellation, address change and refunds.",
        "Order status, cancel, thikana change ar refund niye amra help korte pari.",
        "অর্ডারের অবস্থা, বাতিল, ঠিকানা বদল ও রিফান্ডে আমরা সাহায্য করতে পারি।"),
}
# voice_confirm_needed: what we heard, and what to type if that is right
VOICE_CONFIRM = {
    "cancel": _t(
        "We heard: cancel order {order_id}. We do not change orders from a voice note, so nothing "
        "has changed. To confirm, please type: cancel {order_id}",
        "Amra shunlam: order {order_id} cancel. Voice note theke order change kora hoy na, tai "
        "kichu change hoy nai. Confirm korte likhe pathan: cancel {order_id}",
        "আমরা শুনেছি: অর্ডার {order_id} বাতিল। ভয়েস নোট থেকে অর্ডার বদলানো হয় না, তাই কিছু বদলায়নি। "
        "নিশ্চিত করতে লিখে পাঠান: cancel {order_id}"),
    "address_change": _t(
        "We heard: change the delivery address of order {order_id}. We do not change orders from "
        'a voice note, so nothing has changed. To confirm, please type "{order_id} address:" '
        "and then the full new address.",
        "Amra shunlam: order {order_id} er thikana change. Voice note theke order change kora "
        'hoy na, tai kichu change hoy nai. Confirm korte likhe pathan "{order_id} address:" '
        "tarpor puro notun thikana.",
        "আমরা শুনেছি: অর্ডার {order_id} এর ঠিকানা বদল। ভয়েস নোট থেকে অর্ডার বদলানো হয় না, তাই কিছু "
        'বদলায়নি। নিশ্চিত করতে "{order_id} ঠিকানা:" লিখে তারপর সম্পূর্ণ নতুন ঠিকানা পাঠান।'),
}
# added when a photo came with a cancel or an address change, which is not done from that message
OTHER_IGNORED = _t("Nothing else was changed; please send other requests without a photo.",
                   "Ar kichu change kora hoy nai; onno kichu lagle photo chara message pathan.",
                   "আর কিছু বদলানো হয়নি; অন্য কিছুর জন্য ছবি ছাড়া বার্তা পাঠান।")
_OFFERS_A_PERSON = {
    "order_not_found", "no_orders", "cancel_not_allowed", "address_not_allowed",
    "refund_already_requested", "stale_not_acted", "answer_from_policy", "nothing_paid",
}
DELIVERY = _t("Delivery takes {dhaka} days in Dhaka and {outside} days outside Dhaka.",
              "Delivery Dhaka te {dhaka} din, Dhaka r baire {outside} din lage.",
              "ডেলিভারিতে ঢাকায় {dhaka} দিন, ঢাকার বাইরে {outside} দিন লাগে।")
CANCEL_HINT = _t('To cancel it, write "cancel {order_id}".',
                 'Cancel korte "cancel {order_id}" likhe pathan.',
                 'বাতিল করতে "cancel {order_id}" লিখে পাঠান।')


def _return_parts(facts):
    """What the policy rules say about returns, or nothing if they do not say."""
    if facts.get("returns") is False:
        damaged = facts.get("damaged_refund") and facts.get("damaged_report_hours")
        return [NO_RETURNS, DAMAGED] if damaged else [NO_RETURNS]
    if not (facts.get("returns") and facts.get("return_days")):
        return []
    parts = [RETURNS]
    if facts.get("sale_items_now") and facts.get("sale_return_days"):
        parts.append(SALE_RETURNS)
    if facts.get("sealed_only"):
        parts.append(SEALED)
    return parts


def template_reply(outcome, facts, language):
    by_action = outcome == "voice_confirm_needed"
    parts = [VOICE_CONFIRM[facts["action"]] if by_action else REPLIES[outcome]]
    if outcome == "answer_from_policy" and facts.get("intent") == "return_question":
        parts = _return_parts(facts) or parts
    if outcome in ("cancel_not_allowed", "address_not_allowed"):
        parts.append(REASONS[facts["reason"]])
    if outcome == "cancelled":
        parts.append(REFUNDS[facts["refund"]])
    if outcome == "handed_over" and facts.get("photo_received"):
        parts.append(REPLIES["photo_received"])
    if outcome == "photo_received" and facts.get("other_ignored"):
        parts.append(OTHER_IGNORED)
    if outcome == "nothing_paid" and facts.get("status") != "cancelled":
        parts.append(CANCEL_HINT)
    if outcome == "refund_pending_approval" and facts.get("photo_required"):
        parts.append(PHOTO)
    if facts.get("delivery_days"):
        parts.append(DELIVERY)
    # "not confirmed yet" is only said where the status is
    if outcome in _OFFERS_A_PERSON or (facts.get("status") == "unknown"
                                       and outcome != "photo_received"):
        parts.append(OFFER)

    values = dict(facts) | facts.get("delivery_days", {})
    if facts.get("status"):
        values["status"] = STATUS[facts["status"]][language]
    if "orders" in facts:
        values["orders"] = ", ".join(
            f"{o['order_id']} ({o['item']}, {STATUS[o['status']][language]})"
            for o in facts["orders"]
        )
    if "sale_items_now" in facts:
        values["items"] = ", ".join(facts["sale_items_now"])
    return " ".join(part[language].format(**values) for part in parts)


# --- one incoming event ---

POLL_S = 0.05
PROCESSING_WAIT_S = 5.0
EARLIER_WAIT_S = 20.0  # for an earlier message that is here but not decided yet
STUCK_AFTER_S = 30  # an unfinished event this old was left by a request that died
VOICE_STUCK_AFTER_S = 60  # a voice note may also wait for both speech providers
MIN_TRANSCRIPT_CHARS = 5  # "human" and "মানুষ" pass; the noise heard in silence mostly does not
MAX_TRANSCRIPT_CHARS = 2000  # the same limit as typed text


class EventIdReused(Exception):
    """This event_id already belongs to another sender's message, or to one with another photo."""


class StillProcessing(Exception):
    """A copy of an event that is not answered yet. The sender should try again."""


def handle_event(llm, tenant, phone, event_id, seq, sent_at, text, audio=None, speech=None,
                 image=None, eyes=None):
    """Act on one event at most once, and return the response for it.

    `audio` is (bytes, mime type) of a voice note and `speech` turns it into text.
    `image` is (bytes, mime type) of a damage photo and `eyes` says what it shows.
    Safe to repeat: the decision commits together with the event leaving 'received'.
    """
    started = time.monotonic()
    audio_sha256 = hashlib.sha256(audio[0]).hexdigest() if audio else None
    image_sha256 = hashlib.sha256(image[0]).hexdigest() if image else None
    event, ours = _store_event(tenant, phone, event_id, seq, sent_at, text, audio_sha256,
                               image_sha256)
    if event["from_phone"] != phone:
        raise EventIdReused(event_id)
    # a retry is answered from what was stored first, not from what it carries now
    seq, sent_at, text = event["seq"], event["sent_at"], event["text"]
    copy = "abandoned" in event  # this request did not store the event
    if not ours:  # the message is not read again
        return _answer_duplicate(tenant, event_id, text, started, copy)
    if image_sha256 != event["image_sha256"]:  # an undecided event retried with another photo
        raise EventIdReused(event_id)

    # read the message before any lock, holding no connection
    voice = event["audio_sha256"] is not None
    message, understood = text, True
    if voice:  # its transcript is the message, after whatever was typed with it
        heard = event["transcript"]
        if heard is None:
            heard = _transcribe(speech, event, audio)
        understood = len(re.sub(r"[\s.,!?।'\"…\-]", "", heard)) >= MIN_TRANSCRIPT_CHARS
        message = "\n".join(filter(None, (text, heard)))
    reading = None
    if understood and (message or not image):  # a photo alone has no words to read
        reading = llm.extract(message, tenant=tenant, event_id=event_id)

    waiting_since = time.monotonic()
    gap_wait = float(os.getenv("GAP_WAIT_S") or 2)
    while True:
        with db.connection() as conn:
            last_seq = _lock_conversation(conn, tenant, phone)
            state = conn.execute(
                "SELECT state FROM events WHERE tenant = %s AND event_id = %s", (tenant, event_id)
            ).fetchone()["state"]
            if state != "received":
                break
            wait = 0
            if seq > last_seq + 1:
                earlier_is_here = _earlier_undecided(conn, tenant, phone, last_seq, seq)
                wait = EARLIER_WAIT_S if earlier_is_here else gap_wait
            if time.monotonic() - waiting_since >= wait:
                response, facts, policy, photo_for = _decide(
                    conn, tenant, phone, event_id, seq, last_seq, sent_at, message, reading, voice,
                    image)
                break
        time.sleep(POLL_S)  # an earlier message may still be on its way

    if state != "received":
        return _answer_duplicate(tenant, event_id, message, started, copy)

    # no lock is held while the photo is looked at and the reply is written
    if photo_for:
        eyes.check_attached(tenant, phone, event_id, photo_for, image)
    reply, replied_by = llm.write_reply(
        response["language"], response["outcome"], facts, policy["body"] if policy else "",
        message, tenant=tenant, event_id=event_id, rules=policy["rules"] if policy else None,
    )
    response |= {"reply": reply, "replied_by": replied_by, "latency_ms": _ms_since(started)}
    with db.connection() as conn:
        saved = _finish(conn, response, facts)
    # if this took so long that recovery answered first, that answer stands
    return response if saved else _answer_duplicate(tenant, event_id, message, started, copy)


def _transcribe(speech, event, audio):
    """What the voice note says, order numbers normalised, stored on the event and audited.

    "" if nothing heard it, or if a retry brought other audio than the event was stored with.
    """
    tenant, event_id, sha256 = event["tenant"], event["event_id"], event["audio_sha256"]
    if not (audio and hashlib.sha256(audio[0]).hexdigest() == sha256):
        return ""
    result = speech.transcribe(*audio, tenant=tenant, event_id=event_id)
    raw, model = result or (None, None)
    heard = normalise((raw or "").replace("\x00", ""))[:MAX_TRANSCRIPT_CHARS]
    with db.connection() as conn:
        audit.record(
            conn, tenant, f"stt:{model}" if model else "system", "transcription",
            inputs={"audio_sha256": sha256, "audio_bytes": len(audio[0])},
            outputs={"raw": raw, "normalised": heard}, event_id=event_id,
        )
        if result:  # after a failure the column stays empty, so a retry can try again
            conn.execute("UPDATE events SET transcript = %s WHERE tenant = %s AND event_id = %s",
                         (heard, tenant, event_id))
    return heard


def _finish(conn, response, facts):
    """Store the reply and mark the event done. False if it already was."""
    tenant, event_id = response["tenant"], response["event_id"]
    saved = conn.execute(
        "UPDATE events SET state = 'done', reply = %s"
        " WHERE tenant = %s AND event_id = %s AND state = 'processing'",
        (Jsonb(response), tenant, event_id),
    ).rowcount
    if saved:
        audit.record(
            conn, tenant, response["replied_by"], "reply",
            inputs={"outcome": response["outcome"], "facts": facts},
            outputs={"reply": response["reply"]},
            policy_version=response["policy_version"], event_id=event_id,
        )
    return bool(saved)


def recover_events(tenant=None, event_id=None):
    """Answer events whose app died after deciding, from the stored decision.

    All of them, or only the given one. Nothing is decided again.
    """
    with db.connection() as conn:
        events = conn.execute(
            "SELECT reply FROM events WHERE state = 'processing'"
            " AND coalesce(decided_at, received_at) < now() - make_interval(secs => %s)"
            " AND (%s::text IS NULL OR (tenant = %s AND event_id = %s))"
            " FOR UPDATE SKIP LOCKED",
            (STUCK_AFTER_S, event_id, tenant, event_id),
        ).fetchall()
        for event in events:
            response = event["reply"]
            facts = response.pop("facts")
            reply = template_reply(response["outcome"], facts, response["language"])
            _finish(conn, response | {"reply": reply, "replied_by": "template"}, facts)


def _ms_since(started):
    return round((time.monotonic() - started) * 1000)


def _store_event(tenant, phone, event_id, seq, sent_at, text, audio_sha256=None,
                 image_sha256=None):
    """The event as first stored, and whether this request is the one to handle it.

    It is if the event is new, or if it was stored long ago and never decided.
    """
    with db.connection() as conn:
        event = conn.execute(
            "INSERT INTO events (tenant, event_id, from_phone, seq, sent_at, text, audio_sha256,"
            " image_sha256) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT DO NOTHING RETURNING *",
            (tenant, event_id, phone, seq, sent_at, text, audio_sha256, image_sha256),
        ).fetchone()
        if event:
            audit.record(
                conn, tenant, "system", "event_received",
                inputs={"from": phone, "seq": seq, "sent_at": sent_at.isoformat(), "text": text,
                        "audio_sha256": audio_sha256, "image_sha256": image_sha256},
                event_id=event_id,
            )
            return event, True
        event = conn.execute(
            "SELECT *, state = 'received' AND received_at < now() - make_interval(secs =>"
            " CASE WHEN audio_sha256 IS NULL THEN %s ELSE %s END) AS abandoned"
            " FROM events WHERE tenant = %s AND event_id = %s",
            (STUCK_AFTER_S, VOICE_STUCK_AFTER_S, tenant, event_id),
        ).fetchone()
        return event, event["abandoned"]


def _lock_conversation(conn, tenant, phone):
    """Hold this customer until the transaction ends. Returns the last seq handled."""
    conn.execute(
        "INSERT INTO conversations (tenant, phone) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (tenant, phone),
    )
    return conn.execute(
        "SELECT last_seq_done FROM conversations WHERE tenant = %s AND phone = %s FOR UPDATE",
        (tenant, phone),
    ).fetchone()["last_seq_done"]


def _earlier_undecided(conn, tenant, phone, last_seq, seq):
    return conn.execute(
        "SELECT 1 FROM events WHERE tenant = %s AND from_phone = %s AND seq > %s AND seq < %s"
        " AND state = 'received' LIMIT 1",
        (tenant, phone, last_seq, seq),
    ).fetchone() is not None


def _decide(conn, tenant, phone, event_id, seq, last_seq, sent_at, message, reading, voice, image):
    """Decide and record it, on the transaction that holds the conversation.

    `reading` is None for a voice note that could not be made out, and for a photo without words.
    """
    if reading:
        intent, language, new_address = reading.intent, reading.language, reading.new_address
        # a number the customer gave is never dropped, or another order could be acted on
        order_id = reading.order_id or next(iter(order_ids(message)), None)
        audit.record(conn, tenant, reading.source, "extraction", inputs={"text": message},
                     outputs=reading.model_dump(), event_id=event_id)
    elif image and not message and not voice:
        intent, language, new_address = "other", _last_language(conn, tenant, phone), None
        order_id = None
    else:
        intent, language, new_address = UNHEARD, detect_language(message), None
        order_id = None
    stale = seq <= last_seq
    decision = decide(conn, tenant, phone, intent, order_id, new_address,
                      sent_at, stale, event_id, voice, image)
    policy = current_policy(tenant, sent_at, conn)

    # what this event created, plus an earlier action the decision points back to
    actions = conn.execute(
        "SELECT id, kind, state, order_id, amount_bdt FROM actions"
        " WHERE tenant = %s AND phone = %s AND (event_id = %s OR id = %s) ORDER BY id",
        (tenant, phone, event_id, decision.action["id"] if decision.action else None),
    ).fetchall()
    response = {
        "event_id": event_id, "tenant": tenant, "reply": None, "language": language,
        "outcome": decision.outcome, "actions": actions,
        "policy_version": decision.policy_version, "duplicate": False, "stale": stale,
    }
    conn.execute(
        "UPDATE events SET state = 'processing', decided_at = now(), reply = %s"
        " WHERE tenant = %s AND event_id = %s",
        (Jsonb(response | {"facts": decision.facts}), tenant, event_id),
    )
    conn.execute(
        "UPDATE conversations SET last_seq_done = greatest(last_seq_done, %s)"
        " WHERE tenant = %s AND phone = %s",
        (seq, tenant, phone),
    )
    return response, decision.facts, policy, decision.photo_for


def _last_language(conn, tenant, phone):
    """The language this customer was last answered in, for a photo that says nothing."""
    last = conn.execute(
        "SELECT reply->>'language' AS language FROM events WHERE tenant = %s AND from_phone = %s"
        " AND state = 'done' ORDER BY seq DESC, received_at DESC LIMIT 1", (tenant, phone),
    ).fetchone()
    return last["language"] if last else "en"


def _answer_duplicate(tenant, event_id, text, started, copy):
    """The stored response, waiting briefly if another request is still writing it.

    If it is still not there, a copy raises StillProcessing and the original gets a holding reply.
    """
    recover_events(tenant, event_id)
    deadline = time.monotonic() + PROCESSING_WAIT_S
    while True:
        with db.connection() as conn:
            event = conn.execute(
                "SELECT state, reply FROM events WHERE tenant = %s AND event_id = %s",
                (tenant, event_id),
            ).fetchone()
            if event["state"] == "done" or time.monotonic() >= deadline:
                audit.record(conn, tenant, "system", "duplicate_ignored",
                             inputs={"state": event["state"]}, event_id=event_id)
                break
        time.sleep(POLL_S)

    if event["state"] == "done":
        response = event["reply"]
    elif copy:
        raise StillProcessing(event_id)
    else:
        language = detect_language(text)
        response = {
            "event_id": event_id, "tenant": tenant,
            "reply": template_reply("working_on_it", {}, language), "language": language,
            "outcome": "working_on_it", "actions": [], "policy_version": None, "stale": False,
            "replied_by": "template",
        }
    return response | {"duplicate": True, "latency_ms": _ms_since(started)}
