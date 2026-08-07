# Setting Up Google Maps Platform (Geocoding + Places API)

**Who this is for:** anyone setting up accurate property geocoding for Propguru, even with zero prior Google Cloud experience. Follow the steps in order — none of them require coding.

**What you're building:** a new, dedicated Google Cloud project with its own API key, used *only* for looking up real-world addresses (Geocoding API) and nearby places like schools/hospitals/airports (Places API). This key is completely separate from any other Google/Gemini key already in use elsewhere in this project — nothing else depends on it, and it doesn't affect anything else if you skip this or get it wrong.

**Why a separate project/key:** keeps billing, quotas, and security restrictions for Maps isolated from anything else. If this key is ever compromised or needs to be rotated, nothing else is affected.

**What happens once you're done:** you'll add one line to a config file and restart the app. From that point on, every property's location — and every "distance to nearest X" calculation — is looked up automatically using Google's data, which is far more complete and accurate for real addresses than the free service the app currently falls back to. No further manual work is needed per property.

---

## Before you start

- A Google account (a personal Gmail account is fine — it doesn't need to be a company account).
- A credit or debit card. Google Maps Platform requires billing to be enabled on the project **even though there is a generous free monthly credit** (currently $200/month, which comfortably covers normal use for a project like this — see [Costs](#costs--free-tier) below). You will not be charged unless usage genuinely exceeds the free credit.
- About 10–15 minutes.

---

## Step 1 — Create a new Google Cloud project

1. Go to **[console.cloud.google.com](https://console.cloud.google.com)** and sign in with your Google account.
2. At the top of the page, click the **project dropdown** (it will say something like "Select a project" or show an existing project name).
3. In the dialog that opens, click **"New Project"** (top-right of the dialog).
4. Give it a clear name, e.g. `propguru-maps`. Leave "Location"/"Organization" as the default unless you know you need something specific.
5. Click **"Create"**.
6. Wait a few seconds for the notification bell (top-right) to show the project is ready, then click the project dropdown again and **select the new project** — the project name should now appear at the top of the page. **Every step below must be done with this project selected**, not whatever project was selected before.

---

## Step 2 — Enable billing on the project

Maps Platform APIs will not work at all — not even the free tier — until a billing account is linked.

1. In the left-hand menu (click the **☰** icon if you don't see it), go to **Billing**.
2. If you already have a billing account from a previous Google Cloud project, you'll be prompted to **link it** to this new project — do that and skip to Step 3.
3. If you don't have one yet, click **"Link a billing account"** → **"Create billing account"**, and follow the prompts to enter payment details. Google will clearly show you're enrolling in a free trial / free-credit program at this point, not being charged immediately.
4. Confirm the page now shows this project linked to an active billing account.

---

## Step 3 — Enable the two required APIs

You need to turn on two specific APIs for this project — by default, a new project has *no* APIs enabled.

1. In the left-hand menu, go to **APIs & Services → Library** (or go directly to [console.cloud.google.com/apis/library](https://console.cloud.google.com/apis/library)).
2. In the search box, type **`Geocoding API`**. Click on the result named exactly **"Geocoding API"** (published by Google).
3. Click the blue **"Enable"** button. Wait for it to finish (a few seconds).
4. Go back to the API Library (click "Library" in the left menu again, or use the search box at the top).
5. Search for **`Places API (New)`** — make sure you pick the one that says **"(New)"** in the name, not the older plain "Places API." Click on it.
6. Click **"Enable"**.

You should now have both **Geocoding API** and **Places API (New)** enabled. You can double check by going to **APIs & Services → Enabled APIs & services** — both should be listed.

---

## Step 4 — Create an API key

1. In the left-hand menu, go to **APIs & Services → Credentials**.
2. Click **"+ Create Credentials"** at the top, then choose **"API key"**.
3. A dialog will pop up showing your new key (a long string starting with `AIza...`). Click the **copy icon** next to it and paste it somewhere safe temporarily (a text editor) — you'll need it in Step 6.
4. Click **"Close"** (don't restrict it yet from this popup — go to the next step instead, it's clearer done from the main Credentials page).

---

## Step 5 — Restrict the key (strongly recommended)

This step limits what the key can be used for, so if it ever leaks (e.g. accidentally committed to a public repo), the damage is contained. It doesn't affect functionality if done correctly.

1. On the **Credentials** page, find the key you just created in the list and click on its name to edit it.
2. Under **"API restrictions"**, select **"Restrict key"**.
3. In the dropdown that appears, check **only**:
   - ✅ Geocoding API
   - ✅ Places API (New)
   
   Leave everything else unchecked.
4. Under **"Application restrictions"**, you can leave this as **"None"** for now, since this key is used by a backend server, not a public webpage or mobile app. (If you want to lock it down further later, "IP addresses" restriction is the right choice for a server — but this requires knowing your server's fixed outbound IP address, which is out of scope for this guide.)
5. Click **"Save"** at the bottom.

---

## Step 6 — Add the key to this project

1. In this repository, find the `.env` file in the project root (if it doesn't exist yet, copy `.env.example` to `.env` first).
2. Add this line (replace `YOUR_KEY_HERE` with the key you copied in Step 4):
   ```
   GOOGLE_MAPS_API_KEY=YOUR_KEY_HERE
   ```
3. Save the file.

**Important:** this is a *different* variable from `GOOGLE_API_KEY` (which may already exist in your `.env` for an unrelated feature) — don't overwrite that one, just add this new line alongside it.

---

## Step 7 — Restart and verify

1. From the project root, restart the API and worker containers so they pick up the new environment variable:
   ```bash
   docker compose up -d api worker --build
   ```
2. Wait about 15–20 seconds for the containers to fully start (`docker compose logs api --tail 20` should show `Uvicorn running on http://0.0.0.0:8000`).
3. Verify the key is actually loaded into the container:
   ```bash
   docker compose exec api printenv GOOGLE_MAPS_API_KEY
   ```
   This should print your key (not blank).
4. Trigger a re-geocode on any existing property to confirm Google is now being used. Replace `<property_id>` with a real one (you can find it via the Deals page or `GET /api/v1/propguru/deals`):
   ```bash
   curl -s -X POST "http://localhost:8000/api/v1/propguru/properties/<property_id>/regeocode" \
     -H "X-API-Key: dev-secret-key-change-in-prod" | python3 -m json.tool
   ```
   Look at the `"precision"` field in the response:
   - If it now returns a genuinely new, tighter set of coordinates (not `"city"` or `"pincode"`), Google successfully resolved the address — the fix is live.
   - If you still get an error or a coarse result, see [Troubleshooting](#troubleshooting) below.

From this point on, **every property's location and every proximity/distance calculation across the whole app automatically uses this — no further setup is needed per property.**

---

## Costs / free tier

- Google Maps Platform gives **$200 of free usage every month**, automatically, no separate signup step required — it's applied to your billing account by default.
- Geocoding API and Places API (New) calls both cost a few dollars per 1,000 requests (Google's exact current pricing is at [mapsplatform.google.com/pricing](https://mapsplatform.google.com/pricing)) — for a normal amount of property evaluation activity, this project will very likely stay within the free credit every month.
- You can set a **budget alert** (Billing → Budgets & alerts) to get an email if usage ever approaches a spending threshold you choose, so there are no surprises.

---

## Troubleshooting

**"This API key is not authorized to use this service or API"**
The key exists and is valid, but the specific API hasn't been enabled on this project, or the key's own restrictions (Step 5) don't include it. Re-check Step 3 (both APIs enabled) and Step 5 (both APIs checked under "API restrictions" on the key itself).

**"Requests to this API ... are blocked" / `API_KEY_SERVICE_BLOCKED`**
Same root cause as above — the key's restriction list doesn't include the API being called. Go back to Step 5 and confirm both APIs are checked.

**"You're calling a legacy API, which is not enabled for your project"**
This means you enabled the *old* "Places API" instead of **"Places API (New)"** in Step 3 — go back and make sure you enabled the one with "(New)" in its name specifically.

**Nothing seems to change after restarting**
Double check the exact variable name is `GOOGLE_MAPS_API_KEY` (not `GOOGLE_API_KEY`, which is a different, unrelated key some other feature in this project may use) and that `docker compose exec api printenv GOOGLE_MAPS_API_KEY` actually prints your key. If it prints nothing, the `.env` file wasn't picked up — confirm it's in the project root (same folder as `docker-compose.yml`) and that you ran `docker compose up -d api worker --build` (not just a plain restart) after saving it.

**Billing says "trial" and I'm worried about being charged**
Google's free trial/free-credit program is separate from your card being charged — you will see clear prompts if you ever need to explicitly upgrade out of the free-credit tier. For the usage this project generates, you are very unlikely to exceed the $200/month Maps-specific free credit at all.
