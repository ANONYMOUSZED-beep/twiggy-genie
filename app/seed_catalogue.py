"""Seed a new local SQLite catalogue from the organizer's unmodified v1 archive."""
import argparse
from contextlib import closing, suppress
import json
import os
from pathlib import Path
import sqlite3
from tempfile import mkstemp
from typing import Annotated, Literal
from zipfile import ZipFile

from pydantic import BaseModel, ConfigDict, Field

from app.catalogue import ALLERGENS, catalogue_db_path, normalize_allergen

IDRestaurant = Annotated[str, Field(pattern=r"^R[0-9]{3}$")]
IDDish = Annotated[str, Field(pattern=r"^D[0-9]{4}$")]
Text = Annotated[str, Field(min_length=1, max_length=200)]
Score = Annotated[float, Field(ge=0, le=5)]


class SeedRestaurant(BaseModel):
    # The organizer warns about instructions embedded in descriptions. Only
    # these allowlisted fields are ingested; description is never read as a field.
    model_config = ConfigDict(strict=True, extra="ignore")
    id: IDRestaurant
    name: Text
    city: Text
    cuisine: Text
    rating: Score
    is_open: bool
    lat: Annotated[float, Field(ge=-90, le=90)]
    lng: Annotated[float, Field(ge=-180, le=180)]


class SeedDish(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    id: IDDish
    restaurant_id: IDRestaurant
    name: Text
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    # The actual organizer rows include 0, even though their README says 1–5.
    spice_level: Annotated[int, Field(ge=0, le=5)]
    allergens: list[Text]
    price: Annotated[int, Field(ge=0)]
    prep_minutes: Annotated[int, Field(ge=1)]
    rating: Score


def load_rows(z: ZipFile, name: str, count: int) -> list[dict]:
    member = z.getinfo("twiggy_genie_v1/" + name)
    if member.file_size > 4_000_000:
        raise ValueError("Unexpected catalogue member size")
    rows = json.loads(z.read(member))
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError(f"Expected {count} official {name} rows")
    return rows


def seed_catalogue(archive: Path, destination: Path) -> tuple[int, int]:
    with ZipFile(archive) as z:
        restaurants = [SeedRestaurant.model_validate(row) for row in load_rows(z, "restaurants.json", 120)]
        dishes = [SeedDish.model_validate(row) for row in load_rows(z, "dishes.json", 3000)]
    dish_rows = []
    for dish in dishes:
        allergens = sorted({normalize_allergen(x) for x in dish.allergens})
        if not set(allergens) <= ALLERGENS:
            raise ValueError("Unmapped allergen category in organizer dataset")
        dish_rows.append((
            dish.id, dish.restaurant_id, dish.name, dish.veg_type, dish.jain_friendly,
            dish.spice_level, json.dumps(allergens), dish.price, dish.prep_minutes, dish.rating,
        ))
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, staging_name = mkstemp(prefix=".twiggy-seed-", suffix=".sqlite3", dir=destination.parent)
    os.close(fd)
    staging = Path(staging_name)
    try:
        with closing(sqlite3.connect(staging)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.executescript("""
                CREATE TABLE restaurants (
                    id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL, city TEXT NOT NULL,
                    city_key TEXT NOT NULL, cuisine TEXT NOT NULL, rating REAL NOT NULL,
                    is_open INTEGER NOT NULL, lat REAL NOT NULL, lng REAL NOT NULL
                );
                CREATE TABLE dishes (
                    id TEXT PRIMARY KEY NOT NULL, restaurant_id TEXT NOT NULL REFERENCES restaurants(id),
                    name TEXT NOT NULL, veg_type TEXT NOT NULL, jain_friendly INTEGER NOT NULL,
                    spice_level INTEGER NOT NULL, allergens_json TEXT NOT NULL,
                    price INTEGER NOT NULL, prep_minutes INTEGER NOT NULL, rating REAL NOT NULL
                );
                CREATE INDEX restaurants_city_open ON restaurants(city_key, is_open, rating DESC, id);
                CREATE INDEX dishes_by_restaurant_price ON dishes(restaurant_id, price, id);
            """)
            connection.executemany(
                "INSERT INTO restaurants VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(r.id, r.name, r.city, r.city.casefold(), r.cuisine, r.rating, r.is_open, r.lat, r.lng)
                 for r in restaurants],
            )
            connection.executemany("INSERT INTO dishes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", dish_rows)
        staging.replace(destination)
    finally:
        with suppress(FileNotFoundError):
            staging.unlink()
    return len(restaurants), len(dishes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--db", type=Path, default=catalogue_db_path())
    args = parser.parse_args()
    restaurants, dishes = seed_catalogue(args.archive, args.db)
    print(f"Seeded {restaurants} restaurants and {dishes} dishes.")
