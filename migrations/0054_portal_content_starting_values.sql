-- Portal content starting values (owner, 2026-12-10): the phone number,
-- announcement and the 3 questions the Lipa10WIFI login page shows today, so
-- Hotspot > Portal Content starts from what customers already see.
--
-- Only fills the row if nothing has been saved from Ops yet (no one has
-- saved, and phone and FAQ are still empty). Anything saved is left alone,
-- so re-running is safe. Run after 0053.

BEGIN;

INSERT INTO portal_content (id) VALUES (true) ON CONFLICT (id) DO NOTHING;

UPDATE portal_content
SET phone = '0769 606 070',
    announcement = $ann$📢 Lipa10WIFI is getting a new look! Your package & expiry date will not be affected.$ann$,
    faq = $faq$[
  {
    "q": "What is your contact number and how can I reach you?",
    "a": "You can reach us 24/7 through the following channels:\n\n📱 Call, SMS, or WhatsApp:\n0769 606 070 or 0716 419 020\n\nWe're always available to assist you with any issues or questions you may have."
  },
  {
    "q": "Why is the WiFi on my side slow?",
    "a": "There are several reasons why your WiFi might be slow on your end:\n\n1. Weak Signal Strength – If you're far from the hotspot/router, the signal may be weak.\n\n2. Heavy Usage – Streaming, downloads, or large uploads consume more bandwidth.\n\n3. Device Limitations – Some phones or devices may not support higher speeds.\n\n4. Background Apps – Apps running in the background may be using your internet.\n\n5. Obstructions – Walls or physical barriers can interfere with signal strength.\n\n✅ Tip: Try moving closer to the hotspot, disconnect unused devices, and pause background downloads for better performance."
  },
  {
    "q": "My internet stopped working. What should I do?",
    "a": "If your internet suddenly stops working, here are a few things to check:\n\n🕐 Check Your Time/Data Balance – Your session may have expired or your data may be depleted.\n\n🔁 Reconnect to the Network – Forget the WiFi and reconnect, then log in again.\n\n🔄 Restart Your Device – A simple restart can resolve many temporary issues.\n\n💳 Confirm Your Payment – Ensure your payment went through and you received a confirmation.\n\n📶 Check Signal Strength – Weak signal can lead to disconnections.\n\n📡 Possible Internet Outage on Our Side – Sometimes, the issue could be on our end due to a temporary network outage. If this is the case, we’ll do our best to restore service quickly.\n\n📞 Still stuck?\nReach out to us anytime via WhatsApp, call, or SMS on:\n📱 0769 606 070 or 0716 419 020 – We're available 24/7 to help you!"
  }
]$faq$::jsonb
WHERE id
  AND updated_by IS NULL
  AND phone IS NULL
  AND faq = '[]'::jsonb;

COMMIT;
