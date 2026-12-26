# Voice check

Three recordings posted with `eval/send_voice.py` on 26 Dec 2026. The recordings are not in the
repository.

**Before:** none of them gave the expected result through a correctly read order number.
**After** two changes to the Whisper call (below), two did and one did not: `bn_status.mp3` is
still heard as the wrong number.

| File | Brand and phone | Expected |
|---|---|---|
| bn_status.mp3 | greenleaf +8801711000001 | ORD-2003 status |
| banglish_status.mp3 | aurora +8801711000001 | ORD-2001 status |
| en_cancel.mp3 | bytekart +8801762992312 | ORD-1016 voice_confirm_needed |

## After: Whisper prompt and script retry

The two changes, both in `app/speech.py`:

1. Whisper gets a prompt: "Customer support voice note in Bangla, Banglish or English. Order
   numbers look like ORD followed by four digits, for example ORD-5678."
2. A transcript mostly in Arabic or Urdu script is asked for once more with `language="bn"`.

**An earlier prompt was replaced.** It gave ORD-2003 and ORD-1016 as its examples, which are the
right answers for two of these files, and with it all three passed. `bn_status.mp3` passed only
because of that: with no real order number in the prompt it is heard as 2603 again. Those results
are not reported here. ORD-5678 is no order in `data/orders.csv`.

Local app, 26 Dec 2026. All three were transcribed by Groq `whisper-large-v3`, the transcript
was the same before and after normalising, and `gemini-3.1-flash-lite` read it. The files were run
twice with this prompt, the first time with Groq `openai/gpt-oss-20b` reading because Gemini's free
quota was used up; transcripts, outcomes and replies were the same both times.

| File | Before: transcript | Before: outcome | After: transcript | After: outcome |
|---|---|---|---|---|
| bn_status.mp3 | `আমার order ORD-2603 কব এজবে ?` | `order_not_found` | `আমার order ORD-2603 কব এজ্বে?` | `order_not_found`, still wrong |
| banglish_status.mp3 | `ہمارا اوڈر اوارڈی 2001 ہے اسٹیٹس کی` | `order_status`, by luck | `আমার order ORD-2001-R status-key.` | `order_status` |
| en_cancel.mp3 | `Please cancel order over the 1016.` | `ask_which_order` | `Please cancel order ORD-1016.` | `voice_confirm_needed` |

banglish_status.mp3 was the only one asked for twice. Its transcript is now in Bangla script, so the
reply is in Bangla, not Banglish:

- bn_status.mp3: এই ফোন নম্বরে সেই অর্ডারটি পাওয়া যায়নি। অর্ডার নম্বরটি দেখে নিন। "মানুষ" লিখে পাঠান, আমাদের দলের একজন আপনাকে সাহায্য করবেন।
- banglish_status.mp3: অর্ডার ORD-2001 (Jamdani saree, BDT 6800): ডেলিভারি হয়েছে।
- en_cancel.mp3: We heard: cancel order ORD-1016. We do not change orders from a voice note, so nothing has changed. To confirm, please type: cancel ORD-1016

## After: live app

https://fde-support-app.onrender.com, commit `965e81d`, 26 Dec 2026. One file was sent,
banglish_status.mp3, because it goes through both changes. Its raw and normalised transcript
(`আমার order ORD-2001-R status-key.`), outcome (`order_status`) and reply were the same as locally.
The other two files have not been run on the live app since the changes.

## Before: local app

All three were transcribed by Groq `whisper-large-v3`.

### bn_status.mp3: wrong

- Raw transcript: `আমার order ORD-2603 কব এজবে ?`
- Normalised: `আমার order ORD-2603 কব এজবে ?`
- Outcome: `order_not_found`
- Reply: এই ফোন নম্বরে সেই অর্ডারটি পাওয়া যায়নি। অর্ডার নম্বরটি দেখে নিন। "মানুষ" লিখে পাঠান, আমাদের দলের একজন আপনাকে সাহায্য করবেন।

The number was heard as 2603 instead of 2003.

### banglish_status.mp3: expected outcome, transcript wrong

- Raw transcript: `ہمارا اوڈر اوارڈی 2001 ہے اسٹیٹس کی`
- Normalised: `ہمارا اوڈر اوارڈی 2001 ہے اسٹیٹس کی`
- Outcome: `order_status`
- Reply: Order ORD-2001 (Jamdani saree, BDT 6800): delivered.

Whisper wrote the speech in Urdu script, so no order number was recognised. The status is right
only because this phone has one order at this brand. The reply came out in English, not Banglish.

### en_cancel.mp3: wrong

- Raw transcript: `Please cancel order over the 1016.`
- Normalised: `Please cancel order over the 1016.`
- Outcome: `ask_which_order`
- Reply: Which order do you mean? Please send the order number: ORD-1016 (27-inch monitor, placed), ORD-1052 (Wireless earbuds, delivered)

"ORD" was heard as "over the". Nothing was cancelled.

## Before: live app

https://fde-support-app.onrender.com, commit `2325c95`, after the release. All three were again
transcribed by Groq `whisper-large-v3`, and the raw transcript, normalised transcript, outcome and
reply were the same as locally, character for character.

| File | Raw and normalised transcript | Outcome | Reply |
|---|---|---|---|
| bn_status.mp3 | `আমার order ORD-2603 কব এজবে ?` | `order_not_found` | এই ফোন নম্বরে সেই অর্ডারটি পাওয়া যায়নি। অর্ডার নম্বরটি দেখে নিন। "মানুষ" লিখে পাঠান, আমাদের দলের একজন আপনাকে সাহায্য করবেন। |
| banglish_status.mp3 | `ہمارا اوڈر اوارڈی 2001 ہے اسٹیٹس کی` | `order_status` | Order ORD-2001 (Jamdani saree, BDT 6800): delivered. |
| en_cancel.mp3 | `Please cancel order over the 1016.` | `ask_which_order` | Which order do you mean? Please send the order number: ORD-1016 (27-inch monitor, placed), ORD-1052 (Wireless earbuds, delivered) |

## Before: Gemini, the fallback, on its own

The same files given to `gemini-3.1-flash-lite` directly, outside the app.

- en_cancel.mp3: heard `Please cancel order ORD1016.`, normalised `Please cancel order ORD-1016.`
- bn_status.mp3 and banglish_status.mp3: not checked. Gemini's free quota refused both (HTTP 429),
  also on a second try.
