"""Read-only menu and restaurant queries for the organizer's Twiggy v1 data."""
from contextlib import closing, contextmanager
import json
from math import asin, ceil, cos, radians, sin, sqrt
import os
from pathlib import Path
import re
import sqlite3
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

ALLERGENS = frozenset({"dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut"})
ALIASES = {
    "milk": "dairy", "eggs": "egg", "peanuts": "peanut",
    "soya": "soy", "soybean": "soy", "soybeans": "soy",
    "tree_nuts": "tree_nut", "treenut": "tree_nut", "treenuts": "tree_nut",
}
MenuType = Literal["veg", "egg", "nonveg"]
PriceCap = Annotated[float | None, Field(ge=0, strict=True, allow_inf_nan=False)]
RatingFloor = Annotated[float | None, Field(ge=0, le=5, strict=True)]
SpiceFloor = Annotated[int | None, Field(ge=0, le=5, strict=True)]
ETACap = Annotated[int | None, Field(ge=1, le=240, strict=True)]
SearchLimit = Annotated[int, Field(ge=1, le=50, strict=True)]
ReadStatus = Literal["ok", "catalogue_unseeded", "city_mismatch", "not_found", "closed",
                     "needs_delivery_location", "unsupported_allergen"]

# A modeled ETA, not a distance from the user's city center or a routing API.
EARTH_RADIUS_KM = 6371.0088
ROAD_FACTOR = 1.3
TRAVEL_KM_PER_HOUR = 20


class DeliveryPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Annotated[float, Field(ge=-90, le=90, strict=True)]
    lng: Annotated[float, Field(ge=-180, le=180, strict=True)]


class SafetyProfile(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"]
    allergens: list[str]
    city: str
    budget: float


class Dish(BaseModel):
    id: str
    restaurant_id: str
    name: str
    veg_type: MenuType
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    prep_minutes: int
    rating: float
    delivery_eta_minutes: int | None


class Restaurant(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    is_open: bool


class RestaurantMatch(Restaurant):
    matching_dishes: int
    min_matching_price: int
    quickest_eta_minutes: int | None


class SearchResult(BaseModel):
    status: ReadStatus
    restaurants: list[RestaurantMatch] = Field(default_factory=list)


class MenuResult(BaseModel):
    status: ReadStatus
    restaurant: Restaurant | None = None
    dishes: list[Dish] = Field(default_factory=list)


class DishFilters(BaseModel):
    veg: bool | None = None
    max_price: PriceCap = None
    min_spice_level: SpiceFloor = None
    max_eta_minutes: ETACap = None
    delivery_location: DeliveryPoint | None = None


def catalogue_db_path() -> Path:
    return Path(os.getenv("TWIGGY_CATALOGUE_DB_PATH", ".twiggy/catalogue.sqlite3"))


def normalize_allergen(value: str) -> str:
    key = re.sub(r"[\W_]+", "_", value.casefold()).strip("_")
    return ALIASES.get(key, key)


def profile_allergens(profile: SafetyProfile) -> frozenset[str]:
    return frozenset(normalize_allergen(x) for x in profile.allergens)


def preflight(path: Path, profile: SafetyProfile, filters: DishFilters) -> ReadStatus:
    if not path.is_file():
        return "catalogue_unseeded"
    if not profile_allergens(profile) <= ALLERGENS:
        return "unsupported_allergen"
    if filters.max_eta_minutes is not None and filters.delivery_location is None:
        return "needs_delivery_location"
    return "ok"


@contextmanager
def open_catalogue(path: Path):
    # Open a new read-only connection for each request. Values are always bound parameters.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        yield connection


def eta_minutes(prep_minutes: int, restaurant: sqlite3.Row, target: DeliveryPoint | None) -> int | None:
    if target is None:
        return None
    from_lat = radians(restaurant["lat"])
    to_lat = radians(target.lat)
    delta_lat = (to_lat - from_lat) / 2
    delta_lng = radians(target.lng - restaurant["lng"]) / 2
    a = sin(delta_lat) ** 2 + cos(from_lat) * cos(to_lat) * sin(delta_lng) ** 2
    distance_km = 2 * EARTH_RADIUS_KM * asin(min(1.0, sqrt(max(0.0, a))))
    return prep_minutes + ceil(distance_km * ROAD_FACTOR * 60 / TRAVEL_KM_PER_HOUR)


def dish_allergen_tags(row: sqlite3.Row) -> set[str]:
    tags = set(json.loads(row["allergens_json"]))
    if row["veg_type"] == "egg":
        tags.add("egg")
    return tags


def food_block_reason(
    profile: SafetyProfile, row: sqlite3.Row, allergen_tags: set[str],
) -> Literal["allergen", "diet"] | None:
    if allergen_tags & profile_allergens(profile):
        return "allergen"
    veg_type = row["veg_type"]
    is_veg = veg_type == "veg" and "egg" not in allergen_tags
    if profile.diet in ("veg", "jain") and not is_veg:
        return "diet"
    if profile.diet == "jain" and not row["jain_friendly"]:
        return "diet"
    if profile.diet == "eggetarian" and not (is_veg or veg_type == "egg"):
        return "diet"
    return None


def matching_dishes(
    connection: sqlite3.Connection,
    restaurant: sqlite3.Row,
    profile: SafetyProfile,
    filters: DishFilters,
) -> list[Dish]:
    cap = min(profile.budget, filters.max_price) if filters.max_price is not None else profile.budget
    candidates = connection.execute(
        "SELECT * FROM dishes WHERE restaurant_id = ? AND price <= ? ORDER BY price, id",
        (restaurant["id"], cap),
    )
    result = []
    for row in candidates:
        allergen_tags = dish_allergen_tags(row)
        if food_block_reason(profile, row, allergen_tags) is not None:
            continue
        is_veg = row["veg_type"] == "veg" and "egg" not in allergen_tags
        if filters.veg is not None and filters.veg != is_veg:
            continue
        if filters.min_spice_level is not None and row["spice_level"] < filters.min_spice_level:
            continue
        eta = eta_minutes(row["prep_minutes"], restaurant, filters.delivery_location)
        if filters.max_eta_minutes is not None and (eta is None or eta > filters.max_eta_minutes):
            continue
        values = dict(row)
        del values["allergens_json"]
        result.append(Dish.model_validate({
            **values, "jain_friendly": bool(row["jain_friendly"]),
            "allergens": sorted(allergen_tags), "delivery_eta_minutes": eta,
        }))
    return result


def to_restaurant(row: sqlite3.Row) -> Restaurant:
    return Restaurant(
        id=row["id"], name=row["name"], city=row["city"], cuisine=row["cuisine"],
        rating=row["rating"], is_open=bool(row["is_open"]),
    )


def search(
    path: Path, profile: SafetyProfile, filters: DishFilters, *,
    city: str | None = None, cuisine: str | None = None,
    min_rating: RatingFloor = None, limit: SearchLimit = 20,
) -> SearchResult:
    status = preflight(path, profile, filters)
    if status != "ok":
        return SearchResult(status=status)
    city_key = profile.city.strip().casefold()
    if city is not None and city.strip().casefold() != city_key:
        return SearchResult(status="city_mismatch")
    hits = []
    with open_catalogue(path) as connection:
        restaurants = connection.execute(
            "SELECT * FROM restaurants WHERE city_key = ? AND is_open = 1 ORDER BY rating DESC, id",
            (city_key,),
        )
        for restaurant in restaurants:
            if cuisine is not None and restaurant["cuisine"].casefold() != cuisine.strip().casefold():
                continue
            if min_rating is not None and restaurant["rating"] < min_rating:
                continue
            items = matching_dishes(connection, restaurant, profile, filters)
            if items:
                etas = [item.delivery_eta_minutes for item in items if item.delivery_eta_minutes is not None]
                hits.append(RestaurantMatch(
                    **to_restaurant(restaurant).model_dump(),
                    matching_dishes=len(items), min_matching_price=min(i.price for i in items),
                    quickest_eta_minutes=min(etas) if etas else None,
                ))
                if len(hits) >= limit:
                    break
    return SearchResult(status="ok", restaurants=hits)


def menu(path: Path, profile: SafetyProfile, restaurant_id: str, filters: DishFilters) -> MenuResult:
    status = preflight(path, profile, filters)
    if status != "ok":
        return MenuResult(status=status)
    with open_catalogue(path) as connection:
        restaurant = connection.execute(
            "SELECT * FROM restaurants WHERE id = ? AND city_key = ?",
            (restaurant_id.strip().upper(), profile.city.strip().casefold()),
        ).fetchone()
        if restaurant is None:
            return MenuResult(status="not_found")
        summary = to_restaurant(restaurant)
        if not summary.is_open:
            return MenuResult(status="closed", restaurant=summary)
        items = matching_dishes(connection, restaurant, profile, filters)
        return MenuResult(status="ok", restaurant=summary, dishes=items)
