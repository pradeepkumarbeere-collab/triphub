"""One-time provisioning (run by an admin, not the EC2 role): tables, GSIs, SNS topic, sample inventory.
Usage: python setup_aws.py [--region ap-south-1] [--prefix tb]"""
import argparse
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

ROUTES = {
    "bus": [("Vijayawada", "Hyderabad", 750, 40), ("Hyderabad", "Bengaluru", 1100, 40), ("Chennai", "Bengaluru", 650, 40)],
    "train": [("Visakhapatnam", "Chennai", 900, 100), ("Hyderabad", "Delhi", 1800, 100), ("Mumbai", "Pune", 350, 100)],
    "flight": [("Hyderabad", "Delhi", 5200, 150), ("Bengaluru", "Mumbai", 4300, 150), ("Chennai", "Kolkata", 5600, 150)],
}
OPERATORS = {"bus": ("Orange Travels", "Sri Kaleswari"), "train": ("Express 12701", "Superfast 12723"),
             "flight": ("AirIndia AI-540", "IndiGo 6E-211")}
SLOTS = ("06:30", "19:45")
HOTELS = [("Hyderabad", "Deccan Suites", 4200, 20), ("Bengaluru", "Lakeview Inn", 3600, 20), ("Chennai", "Marina Residency", 3900, 20)]


def create_tables(region, prefix):
    c = boto3.client("dynamodb", region_name=region)
    gsi = lambda name, hk, rk: [{"IndexName": name, "KeySchema": [
        {"AttributeName": hk, "KeyType": "HASH"}, {"AttributeName": rk, "KeyType": "RANGE"}],
        "Projection": {"ProjectionType": "ALL"}}]
    S = lambda n: {"AttributeName": n, "AttributeType": "S"}
    specs = [
        dict(TableName=f"{prefix}_users", AttributeDefinitions=[S("email")],
             KeySchema=[{"AttributeName": "email", "KeyType": "HASH"}]),
        dict(TableName=f"{prefix}_inventory", AttributeDefinitions=[S("item_id"), S("travel_type"), S("travel_date")],
             KeySchema=[{"AttributeName": "item_id", "KeyType": "HASH"}],
             GlobalSecondaryIndexes=gsi(f"{prefix}_inventory_type_date", "travel_type", "travel_date")),
        dict(TableName=f"{prefix}_bookings", AttributeDefinitions=[S("booking_id"), S("user_id"), S("created_at")],
             KeySchema=[{"AttributeName": "booking_id", "KeyType": "HASH"}],
             GlobalSecondaryIndexes=gsi(f"{prefix}_bookings_user", "user_id", "created_at")),
    ]
    for spec in specs:
        try:
            c.create_table(BillingMode="PAY_PER_REQUEST", SSESpecification={"Enabled": True}, **spec)
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceInUseException":
                raise
        c.get_waiter("table_exists").wait(TableName=spec["TableName"])


def create_topic(region, prefix):
    return boto3.client("sns", region_name=region).create_topic(Name=f"{prefix}-booking-alerts")["TopicArn"]


def seed(region, prefix, days=30):
    table = boto3.resource("dynamodb", region_name=region).Table(f"{prefix}_inventory")
    start = datetime.now(ZoneInfo(os.environ.get("APP_TZ", "Asia/Kolkata"))).date()
    rows = []
    for d in range(days):
        day = (start + timedelta(days=d)).isoformat()
        for t, routes in ROUTES.items():
            for r, (o, de, fare, seats) in enumerate(routes):
                for s, slot in enumerate(SLOTS):
                    rows.append((f"{t}-{r}-{s}-{day}", t, f"{OPERATORS[t][s]} ({slot})", o, de, day, fare + s * 100, seats))
        for h, (city, name, fare, rooms) in enumerate(HOTELS):
            rows.append((f"hotel-{h}-{day}", "hotel", name, "", city, day, fare, rooms))
    added = 0
    for iid, t, title, o, de, day, fare, seats in rows:
        try:  # insert-only so re-running never resets live availability
            table.put_item(Item={"item_id": iid, "travel_type": t, "title": title, "origin": o,
                                 "destination": de, "origin_key": o.lower(), "destination_key": de.lower(),
                                 "travel_date": day, "fare": fare, "seats_left": seats},
                           ConditionExpression="attribute_not_exists(item_id)")
            added += 1
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
    return added


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "ap-south-1"))
    p.add_argument("--prefix", default=os.environ.get("TABLE_PREFIX", "tb"))
    a = p.parse_args()
    create_tables(a.region, a.prefix)
    arn = create_topic(a.region, a.prefix)
    print(f"Seeded {seed(a.region, a.prefix)} inventory items")
    print(f"SNS_TOPIC_ARN={arn}")
