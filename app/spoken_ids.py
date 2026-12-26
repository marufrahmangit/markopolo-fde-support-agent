"""Spoken order numbers in a transcript, written as ORD-NNNN. Run before anything reads it.

A number is rewritten only when a prefix ("ORD", "order number", "অর্ডার", "#" ...) is followed
by exactly four digits. Anything else stays as it was heard: never guess.
"""
import re
import unicodedata

BANGLA_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
TOKEN = re.compile(r"(?<![0-9])[1-9],[0-9]{3}(?![0-9,])|[0-9]+|[a-z]+|[\u0980-\u09ff\u200c\u200d]+|#",
                   re.I)


def _words(text):
    # "য়" can be typed two ways; NFC makes them one
    return unicodedata.normalize("NFC", text).split()


def _numbers(text, first):
    return {word: first + n for n, group in enumerate(_words(text)) for word in group.split("/")}


# said before the number. These spellings of ORD are replaced along with it ...
SPELLED = [_words(p) for p in ("ord", "o r d", "oh are dee", "ও আর ডি", "ওআরডি", "#")]
# ... and these words are kept: "order number 2003" becomes "order number ORD-2003"
KEPT = [_words(p) for p in (
    "order number", "order no", "order nombor", "order",
    "অর্ডার নম্বর", "অর্ডার নাম্বার", "অর্ডার নং", "অর্ডার",
)]
PREFIXES = sorted(SPELLED + KEPT, key=len, reverse=True)

DIGITS = {}
for row in (
    "zero/oh/o one two three four five six seven eight nine",
    "শূন্য/শুন্য/জিরো এক দুই/দুয় তিন চার পাঁচ/পাচ ছয় সাত আট নয়",
    "জিরো ওয়ান টু থ্রি ফোর ফাইভ সিক্স সেভেন এইট নাইন",
    "shunno/shunyo ek dui tin/teen char pach/panch choy/chhoy sat/shat aat/at noy/noi",
):
    DIGITS |= _numbers(row, 0)
REPEAT = {"double": 2, "triple": 3, "ডাবল": 2, "ট্রিপল": 3}
# ordinary English words too, so they count only when no written digits are beside them
ENGLISH_TOO = {"at", "sat"}

# whole numbers: 1-99, "hundred" and "thousand"
UNDER_100 = DIGITS | _numbers(
    "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen", 10)
UNDER_100 |= {word: 10 * n for n, word in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2)}
UNDER_100 |= _numbers("""
    দশ এগারো/এগার বারো/বার তেরো/তের চৌদ্দ/চোদ্দ পনেরো/পনের ষোলো/ষোল সতেরো/সতের আঠারো/আঠার উনিশ/ঊনিশ
    বিশ/কুড়ি একুশ বাইশ তেইশ চব্বিশ পঁচিশ ছাব্বিশ সাতাশ আটাশ ঊনত্রিশ
    ত্রিশ/তিরিশ একত্রিশ বত্রিশ তেত্রিশ চৌত্রিশ পঁয়ত্রিশ ছত্রিশ সাঁইত্রিশ আটত্রিশ ঊনচল্লিশ
    চল্লিশ একচল্লিশ বিয়াল্লিশ তেতাল্লিশ চুয়াল্লিশ পঁয়তাল্লিশ ছেচল্লিশ সাতচল্লিশ আটচল্লিশ ঊনপঞ্চাশ
    পঞ্চাশ একান্ন বায়ান্ন তিপ্পান্ন চুয়ান্ন পঞ্চান্ন ছাপ্পান্ন সাতান্ন আটান্ন ঊনষাট
    ষাট একষট্টি বাষট্টি তেষট্টি চৌষট্টি পঁয়ষট্টি ছেষট্টি সাতষট্টি আটষট্টি ঊনসত্তর
    সত্তর একাত্তর বাহাত্তর তিয়াত্তর চুয়াত্তর পঁচাত্তর ছিয়াত্তর সাতাত্তর আটাত্তর ঊনআশি
    আশি একাশি বিরাশি তিরাশি চুরাশি পঁচাশি ছিয়াশি সাতাশি আটাশি ঊননব্বই
    নব্বই একানব্বই বিরানব্বই তিরানব্বই চুরানব্বই পঁচানব্বই ছিয়ানব্বই সাতানব্বই আটানব্বই নিরানব্বই
""", 10)
UNDER_100 |= _numbers("""
    dosh egaro baro tero choddo ponero sholo shotero atharo unish
    bish/kuri ekush baish teish chobbish pochish chabbish shatash atash unotrish
    trish/tirish ektrish botrish tetrish choutrish poytrish chotrish shaitrish attrish unochollish
    chollish ekchollish biyallish tetallish chuallish poytallish chechollish shatchollish
    atchollish unoponchash
    ponchash ekanno bayanno tippanno chuanno ponchanno chappanno shatanno atanno unoshat
    shaat/shait ekshotti bashotti teshotti choushotti poyshotti cheshotti shatshotti atshotti
    unoshottor
    shottor ekattor bahattor tiyattor chuattor pochattor chiyattor shatattor atattor unoashi
    ashi ekashi birashi tirashi churashi pochashi chiyashi shatashi atashi unonobboi
    nobboi ekanobboi biranobboi tiranobboi churanobboi pochanobboi chiyanobboi shatanobboi
    atanobboi niranobboi
""", 10)
THOUSAND = set(_words("thousand hajar hazar হাজার"))
HUNDRED = set(_words("hundred sho shoto শ শো শত"))
JOINED_HUNDRED = tuple(_words("শো শত শ sho"))  # "তিনশ", "tinsho"
CURRENCY = set(_words("taka tk bdt টাকা"))


def normalise(text):
    """The text with spoken order numbers as ORD-NNNN and every Bengali digit as ASCII."""
    text = text.translate(BANGLA_DIGITS)
    matches = list(TOKEN.finditer(text))
    words = [unicodedata.normalize("NFC", m[0].lower()) for m in matches]
    gaps = [text[a.end():b.start()] for a, b in zip(matches, matches[1:])]  # gaps[i] follows i

    edits, i = [], 0
    while i < len(words):
        start = None  # the token the replacement begins at, if it takes the prefix with it
        end = i
        while prefix := _prefix_at(words, gaps, end):
            if start is None and prefix in SPELLED:
                start = end
            end += len(prefix)
        if end == i or end >= len(words) or not _joins(gaps[end - 1], r"[\s.,:#\-–—]*"):
            i = max(end, i + 1)
            continue
        number, after = _number(words, gaps, end)
        if number and not (after < len(words) and words[after] in CURRENCY):
            begin = matches[end if start is None else start].start()
            edits.append((begin, matches[after - 1].end(), f"ORD-{number}"))
        i = max(after, end)

    for begin, finish, order_id in reversed(edits):
        text = text[:begin] + order_id + text[finish:]
    return text


def _joins(gap, allowed=r"[\s\-–]*"):
    return re.fullmatch(allowed, gap) is not None


def _prefix_at(words, gaps, i):
    for prefix in PREFIXES:
        end = i + len(prefix)
        if words[i:end] == prefix and all(_joins(g, r"[\s.\-]*") for g in gaps[i:end - 1]):
            return prefix
    return None


def _number(words, gaps, i):
    """(the four digits or None, the index after the number) for the number starting at i."""
    whole, end = _whole(words, gaps, i)
    if whole is None and len(words[i]) == 4 and words[i].isdigit():
        whole, end = words[i], i + 1
    if whole is None and re.fullmatch(r"[1-9],[0-9]{3}", words[i]):
        whole, end = words[i].replace(",", ""), i + 1
    if whole is not None:  # complete in itself: more digits after it make it unclear
        written = words[end - 1][-1].isdigit()  # "2003 ek din age" is not "20031"
        extra = end < len(words) and _joins(gaps[end - 1]) and (
            words[end].isdigit() or (not written and words[end] in DIGITS))
        return (None, end) if extra else (whole, end)

    digits, used, end = "", [], i
    while end < len(words):
        piece, after = _piece(words, gaps, end)
        # a comma or full stop joins single digits ("2, 0, 0, 3") and nothing longer
        if piece is None or (used and not _joins(
                gaps[end - 1], r"[\s\-–.,]*" if len(piece) == len(used[-1]) == 1 else
                r"[\s\-–]*")):
            break
        digits, used, end = digits + piece, used + [piece], after
    spoken = words[i:end]
    if ENGLISH_TOO & set(spoken) and any(word.isdigit() for word in spoken):
        return None, end
    return (digits if len(digits) == 4 else None), end


def _piece(words, gaps, i):
    """(digits, next index) for written digits, a digit word or "double two", else (None, i)."""
    word = words[i]
    if word.isdigit():
        return word, i + 1
    if word in DIGITS:
        return str(DIGITS[word]), i + 1
    if word in REPEAT and i + 1 < len(words) and _joins(gaps[i]):
        digit = DIGITS.get(words[i + 1], words[i + 1])
        if len(str(digit)) == 1 and str(digit).isdigit():
            return str(digit) * REPEAT[word], i + 2
    return None, i


def _whole(words, gaps, i):
    """(a number from 1000 to 9999 said in words, next index), or (None, i)."""
    def word(k):
        return words[k] if k < len(words) and (k == i or _joins(gaps[k - 1])) else ""

    def under_100(k):
        value = UNDER_100.get(word(k))
        if value is None:
            return 0, k
        if value >= 20 and value % 10 == 0 and word(k + 1) in UNDER_100 \
                and word(k).isascii() and 0 < UNDER_100[word(k + 1)] < 10:  # "twenty three"
            return value + UNDER_100[word(k + 1)], k + 2
        return value, k + 1

    def hundreds(k):
        for suffix in JOINED_HUNDRED:
            stem = word(k).removesuffix(suffix)
            if stem != word(k) and 0 < UNDER_100.get(stem, 0) < 100:
                return UNDER_100[stem], k + 1
        value, after = under_100(k)
        return (value, after + 1) if value and word(after) in HUNDRED else (0, k)

    count, k = under_100(i)
    if 0 < count < 10 and word(k) in THOUSAND:
        small, k = hundreds(k + 1)
        if small >= 10:  # "two thousand sixteen hundred" is not a number we know
            return None, i
        total = count * 1000 + small * 100
    else:
        count, k = hundreds(i)  # "fifteen hundred"
        if count < 10:
            return None, i
        total = count * 100
    if word(k) == "and" and word(k + 1) in UNDER_100:
        k += 1
    rest, k = under_100(k)
    return str(total + rest), k
