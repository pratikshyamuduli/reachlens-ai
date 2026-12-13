"""Build original synthetic inputs for the ReachLens demonstration. No network or source datasets."""
import csv
from pathlib import Path
import sqlite3
from contextlib import closing

ROOT = Path(__file__).resolve().parent / "demo_inputs"
SCHEMA = {
    "ads": "ad_id text, campaign_id text, ad_copy text, cta text, media_path text, ad_source text, brand text",
    "case_scopes": """scope_id text, case_id text, country text, region text, audience text, platform text,
        channel text, device text, os text, language text, age_band text, eligible integer, max_spend_usd real""",
    "delivery_report": """delivery_id text, scope_id text, delivery_date text, impressions integer,
        clicks integer, interactions integer, video_starts integer, spend_usd real, ad_id text""",
    "outcome_reports": """report_id text, delivery_id text, event text, stage text, count integer,
        reported_on text, settles_on text, measurement_definition text""",
    "secondary_reports": """report_id text, delivery_id text, metric text, numerator integer,
        denominator integer, window_days integer, reported_on text, settles_on text""",
    "ad_limits": """limit_id text, scope_id text, ad_id text, max_spend_usd real, remaining_capacity integer,
        effective_on text, reported_on text, reason text""",
    "ab_tests": """comparison_id text, arm_id text, delivery_id text, assignment_method text,
        changed_element text, held_fixed text, reported_on text""",
    "video_segment_metrics": """segment_report_id text, delivery_id text, segment_start_ms integer,
        segment_end_ms integer, playbacks_at_start integer, playbacks_at_end integer, cta_clicks integer, reported_on text""",
}

# Each product has two original text-only variants with the same destination.
PRODUCTS = {
    901: ("Fern Atlas", "Weekend greenhouse classes", "paid_enrolment", "Book a class",
          "Grow herbs on a windowsill. Choose a Saturday greenhouse class.",
          "Start a balcony garden. Choose a Saturday greenhouse class."),
    902: ("Spoke Harbor", "City bike maintenance", "completed_service", "Choose a time",
          "Ride more smoothly. Schedule your neighborhood bike tune-up.",
          "Get ready for your commute. Schedule your neighborhood bike tune-up."),
    903: ("Indigo Pressroom", "Printmaking workshops", "paid_reservation", "View dates",
          "Pull your first print. Explore the beginner studio sessions.",
          "Make a two-color poster. Explore the beginner studio sessions."),
}
# Source, scenario, product, objective, budget, per-ad cap, historical results, secondary counts, brief
CASES = [
    ("scored", "garden_12", 901, "cost_per_outcome", 620, 390, (32, 24), (1, 1),
     "How should we divide the remaining class budget to minimize cost per paid enrolment?"),
    ("scored", "garden_28", 901, "max_confirmed_outcomes", 480, 420, (35, 27), (5, 1),
     "Which class ads can grow paid enrolments while keeping the refund rate at or below 8%?"),
    ("scored", "garden_54", 901, "max_confirmed_outcomes", 600, 540, (35, 38), (2, 2),
     "Choose one complete block for the next newsletter. Project enrolments from historical yield, rounding down."),
    ("scored", "bikes_07", 902, "net_value", 840, 540, (30, 42), (1, 3),
     "Each completed service contributes $28 before an incentive of $3. How should we maximize net value?"),
    ("scored", "bikes_31", 902, "cost_per_outcome", 510, 360, (None, 26), (1, 1),
     "One service cohort has not settled. Where can we book safely using only confirmed results?"),
    ("samples", "studio_05", 903, "cost_per_outcome", 970, 340, (25, 36), (1, 2),
     "Review the completed opening-line comparison. Can the balance fund a future test at $90 per arm with a $20 setup fee?"),
    ("samples", "studio_19", 903, "max_confirmed_outcomes", 760, 350, (43, 30), (3, 1),
     "Review the recorded experiment and plan a follow-up at $120 per arm. Does it fit the remaining budget?"),
    ("samples", "garden_61", 901, "cost_per_outcome", 840, 300, (40, 33), (2, 2),
     "Compare the two opening lines and propose a future test costing $100 per arm."),
]

def build():
    (ROOT / "campaign_briefs").mkdir(parents=True, exist_ok=True)
    tables = {name: [] for name in SCHEMA}
    for product, (brand, title, event, cta, *copy) in PRODUCTS.items():
        campaign = f"campaign_{product}"
        brief = (f"# {brand} · {title}\n\n**Campaign ID** " + chr(96) + campaign + chr(96) +
                 f"\n\nSynthetic demo. Count only settled {event.replace('_',' ')} events. "
                 "Keep seven-day refunds at or below 8%. Use only approved local placements.\n")
        (ROOT / "campaign_briefs" / f"{campaign}.md").write_text(brief, encoding="utf8")
        for arm, text in zip("AB", copy):
            tables["ads"].append((f"demo_{product}_{arm}", campaign, text, cta, None, "campaign", brand))
    for source, filename in (("scored", "marketing_requests.csv"), ("samples", "sample_marketing_requests.csv")):
        with (ROOT / filename).open("w", newline="", encoding="utf8") as handle:
            rows = csv.writer(handle)
            rows.writerow("case_id campaign_id question as_of decision_deadline budget_usd objective success_event outcome_value_usd incentive_cost_usd secondary_metric secondary_operator secondary_limit_pct".split())
            for category, case, product, objective, budget, cap, results, refunds, question in CASES:
                if category != source:
                    continue
                event = PRODUCTS[product][2]
                economics = (28, 3) if objective == "net_value" else (None, None)
                rows.writerow((case, f"campaign_{product}", question, "2026-05-15", "2026-06-20",
                               budget, objective, event, *economics, "refund_rate", "<=", 8))
                scope = f"local_{case}"
                tables["case_scopes"].append((scope, case, "US", "Rivermill", "Local residents",
                    "Community journal", "newsletter", "all", "all", "English", "18+", 1, budget))
                for i, arm in enumerate("AB"):
                    ad = f"demo_{product}_{arm}"
                    did = f"run_{case}_{arm}"
                    count = results[i]
                    final_day = "2026-05-20" if count is None else "2026-05-10"
                    tables["delivery_report"].append((did, scope, "2026-05-02", 9000, 380 + i*20, 530, 0, 240, ad))
                    note = "Approved for text-only newsletter copy with a CTA. The spend cap is per ad."
                    if "one complete block" in question:
                        note = f"Newsletter block. Fixed fee ${cap}. Reserve the full placement."
                    tables["ad_limits"].append((f"cap_{did}", scope, ad, cap, None,
                        "2026-05-01", "2026-04-28", note))
                    tables["outcome_reports"].append((f"total_{did}", did, event, "outcome", count,
                        "2026-05-11", final_day, "Unique settled customer records."))
                    if count is None:
                        tables["outcome_reports"].append((f"later_{did}", did, event, "outcome", 55,
                            "2026-05-21", final_day, "Final reconciled customer count."))
                    tables["secondary_reports"].append((f"refunds_{did}", did, "refund_rate",
                        refunds[i] if count else None, count, 7, "2026-05-11", final_day))
                    if category == "samples":
                        tables["ab_tests"].append((f"trial_{case}", arm, did, "Random assignment before delivery",
                            "Opening sentence", "Audience, link, CTA, channel, dates and spend", "2026-05-12"))
    for name, fields in SCHEMA.items():
        with closing(sqlite3.connect(ROOT / (name + ".sqlite"))) as db, db:
            db.execute("DROP TABLE IF EXISTS " + name)
            db.execute(f"CREATE TABLE {name} ({fields})")
            params = ",".join("?" for _ in fields.split(","))
            db.executemany(f"INSERT INTO {name} VALUES ({params})", tables[name])
    print(f"Created {len(CASES)} synthetic requests for {len(PRODUCTS)} fictional campaigns.")


if __name__ == "__main__":
    build()
