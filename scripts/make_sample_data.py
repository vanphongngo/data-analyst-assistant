"""Generate sample campaign tracking data for E2E testing the analyst agent."""

import random
from datetime import datetime, timedelta

import pandas as pd

random.seed(42)

CAMPAIGNS = ["CAMP-X", "CAMP-Y", "CAMP-Z"]
TASKS = ["signup", "first_purchase", "share_referral", "complete_profile", "daily_login"]
CHANNELS = ["facebook", "zalo", "tiktok", "email", "organic"]
NAMES = ["An", "Binh", "Chi", "Dung", "Giang", "Hoa", "Khanh", "Lan", "Minh", "Nam",
         "Oanh", "Phuc", "Quan", "Son", "Thao", "Uyen", "Vy", "Xuan", "Yen", "Tu"]

rows = []
base = datetime(2026, 5, 1)
for i in range(400):
    campaign = random.choices(CAMPAIGNS, weights=[5, 3, 2])[0]
    completed = random.random() < (0.7 if campaign == "CAMP-X" else 0.5)
    ts = base + timedelta(days=random.randint(0, 35), hours=random.randint(0, 23), minutes=random.randint(0, 59))
    rows.append({
        "user_id": f"U{1000 + random.randint(0, 149)}",
        "user_name": random.choice(NAMES) + " " + random.choice(["Nguyen", "Tran", "Le", "Pham", "Vo"]),
        "campaign_code": campaign,
        "task_name": random.choice(TASKS),
        "completed": completed,
        "event_time": ts,
        "reward_points": random.choice([10, 20, 50, 100]) if completed else 0,
        "channel": random.choice(CHANNELS),
    })

df = pd.DataFrame(rows)
out = "tests/sample_campaign_data.xlsx"
df.to_excel(out, index=False, sheet_name="campaign_tracking")
print(f"wrote {out}: {len(df)} rows, campaigns: {df.campaign_code.value_counts().to_dict()}")

# CSV: daily ad spend per campaign/channel (tests CSV parsing + datetime coercion)
spend_rows = []
for day in range(36):
    for campaign in CAMPAIGNS:
        for channel in CHANNELS[:3]:
            spend_rows.append({
                "spend_date": (base + timedelta(days=day)).strftime("%Y-%m-%d"),
                "campaign_code": campaign,
                "channel": channel,
                "ad_spend_usd": round(random.uniform(20, 300), 2),
                "impressions": random.randint(500, 20000),
            })
spend = pd.DataFrame(spend_rows)
out_csv = "tests/sample_ad_spend.csv"
spend.to_csv(out_csv, index=False)
print(f"wrote {out_csv}: {len(spend)} rows")
