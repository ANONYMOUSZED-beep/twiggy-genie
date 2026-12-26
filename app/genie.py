"""A constrained dialogue policy. Only exact approval turns reach checkout."""

import asyncio
import re

from app.catalogue import ALLERGENS, normalize_allergen
from app.ranker import choose

CENTRES = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.059, 72.878),
    "Delhi": (28.622, 77.214),
    "Chennai": (13.069, 80.275),
    "Hyderabad": (17.389, 78.48),
    "Pune": (18.512, 73.874),
}
NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "ten": 10, "ek": 1, "do": 2, "teen": 3}
FOODS = set(
    "mysore masala dosa chettinad chicken upma idli sambar medu vada lemon rice manchurian kung pao chilli paneer schezwan fried egg biryani dum pav bhaji pani puri dabeli bhel sprouts chaat tikka salad millet khichdi rasmalai fruit custard kathi roll jeera chole bhature dal makhani aloo paratha rogan josh grilled bowl fish fry crab prawn curry kadai butter noodles mutton peanut chikki quinoa gulab jamun chocolate brownie".split()
)


def number(word):
    return NUMBERS.get(word, int(word) if word.isdigit() else 1)


def describe(cart):
    return ", ".join(f"{i['quantity']} × {i['name']}" for i in cart["items"]) + f" · ₹{cart['subtotal']}"


def reason(status):
    return {
        "budget_exceeded": "That would exceed your budget. Would you like a cheaper option?",
        "unsupported_allergen": "I can’t verify that allergy against this catalogue.",
        "invalid_confirmation": "That preview expired or changed. Say “preview” to review it again.",
        "cannot_cancel": "Preparation has started or the order is already closed.",
    }.get(status, "I couldn’t do that (" + status.replace("_", " ") + ").")


class Session:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.pending = None
        self.extra = False
        self.constraints = {}

    async def preview(self, call):
        r = await call("preview_order")
        if r["status"] != "ok":
            return (
                "Your cart is empty. What would you like?"
                if r["status"] == "empty_cart"
                else reason(r["status"])
            )
        self.pending = r["confirmation_id"]
        self.extra = False
        warning = " I’ll ask twice because this exceeds ₹2,000." if r["requires_extra_confirmation"] else ""
        return f"Review your cart\n{describe(r['cart'])}.{warning}\nPlace this simulated order? Reply yes to confirm."

    async def respond(self, text, user, call, last):
        q = text.lower().strip(" .!?\n").replace("biryanis", "biryani").replace("prawns", "prawn")
        q = re.sub(r"\bnon[ -]?veg(?:etarian)?\b", "nonveg", q)
        q = q.replace("do kar do", "make it two").replace("kuch teekha", "something spicy")
        pending, self.pending = self.pending, None
        if q in ("yes", "confirm", "yes please", "haan", "ha", "place it", "place order"):
            if not pending:
                return await self.preview(call)
            result = await call(
                "place_order", confirmation_id=pending, confirmed=True, extra_confirmed=self.extra
            )
            if result["status"] == "extra_confirmation_required":
                self.pending, self.extra = pending, True
                return "This costs over ₹2,000. Please reply yes a second time to place it."
            if result["order"]:
                self.constraints = {}
                return (
                    "Order placed! Follow the live updates here. You can cancel before preparation starts."
                )
            return reason(result["status"])
        if q in ("no", "no thanks", "nahi", "stop", "cancel"):
            return "No order placed. Your cart is still here."
        if re.search(r"\b(track|status|where is|cancel order|cancel my order)\b", q):
            if not last:
                return "You have no orders yet."
            r = await call("cancel_order" if "cancel" in q else "track_order", order_id=last.id)
            return (
                "Order " + last.id[:8] + " · " + r["order"]["state"].replace("_", " ").lower()
                if r["order"]
                else reason(r["status"])
            )
        if q in ("checkout", "preview", "cart", "show cart", "show my cart", "order now"):
            return await self.preview(call)
        cart = await call("view_cart")
        if cart["status"] != "ok":
            return reason(cart["status"])
        lines = cart["items"]
        if not lines:
            self.constraints = {}
        if q in ("clear", "clear cart", "empty cart", "empty my cart"):
            for line in lines:
                await call("add_to_cart", dish_id=line["dish_id"], quantity=0, mode="set")
            return "Your cart is empty."
        if re.search(r"\b(usual|reorder|same again)\b", q):
            if not last or last.state == "CANCELLED":
                return "No recent order to repeat. What would you like?"
            if lines:
                return "Please clear your cart before repeating an order."
            for item in last.cart.items:
                result = await call("add_to_cart", dish_id=item.dish_id, quantity=item.quantity)
                if result["status"] != "ok":
                    return "I stopped the reorder. Check your cart. " + reason(result["status"])
            return await self.preview(call)

        if "vegan" in q:
            return "This menu has no vegan certification. Would you like vegetarian options instead?"
        if re.search(r"\b(pizza|burger|sushi|pasta|tacos?|ramen|sandwich|shawarma)\b", q):
            return "That dish is unavailable. What other dish would you like?"
        change = re.search(r"(?:make (?:it|that)|change (?:it )?to|quantity|kar do) (\w+)", q)
        swap = bool(re.search(r"\b(swap|replace|less spicy|milder)\b", q))
        remove = q.startswith(("remove", "delete"))
        old = None
        if change or remove or swap:
            targets = [i for i in lines if set(i["name"].lower().split()) & set(q.split()) & FOODS]
            if not targets and len(lines) == 1 and not (set(q.split()) & FOODS):
                targets = lines
            if len(targets) != 1:
                return "Which dish do you mean?"
            old = targets[0]
            if not swap:
                if change and not (change[1].isdigit() or change[1] in NUMBERS):
                    return "How many portions would you like?"
                count = 0 if remove else number(change[1])
                if count > 20:
                    return "I can add up to 20 portions of a dish."
                if cart["subtotal"] + (count - old["quantity"]) * old["unit_price"] > self.constraints.get(
                    "cap", user.budget
                ):
                    return reason("budget_exceeded")
                r = await call("add_to_cart", dish_id=old["dish_id"], quantity=count, mode="set")
                return await self.preview(call) if r["status"] == "ok" else reason(r["status"])
            q = re.split(r"\b(?:for|with)\b", q)[-1]

        q = re.sub(r"\b(?:no|without|avoid) (?:any )?nuts?\b", "no peanut no tree nuts", q)
        q = re.sub(r"\b(?:no|without|avoid|allergic to) ([a-z]+) (?:or|and) ([a-z]+)", r"no \1 no \2", q)
        count_match = re.search(
            r"\b(?:for |order |add |get me |^)(\d+|one|two|three|four|five|ten|ek|do|teen)\b(?!\s*(?:min|rupee))",
            q,
        )
        qty = old["quantity"] if old else number(count_match[1]) if count_match else 1
        if not 1 <= qty <= 20:
            return "How many portions would you like, between 1 and 20?"
        budget = re.search(
            r"(?:under|below|within|up to|max|budget(?: of)?|less than|₹)\s*(?:rs\.?|₹)?\s*(\d+)", q
        )
        cap = min(self.constraints.get("cap", user.budget), int(budget[1]) if budget else user.budget)
        remaining = cap - cart["subtotal"] + (old["line_total"] if old else 0)
        if remaining <= 0:
            return reason("budget_exceeded")
        excluded = set(self.constraints.get("excluded", []))
        for match in re.finditer(
            r"(?:without|no|avoid|allergic to|allergy to)\s+([a-z_]+(?: nuts?)?)|([a-z_]+(?: nuts?)?)[- ]free",
            q,
        ):
            tag = normalize_allergen(match[1] or match[2])
            if tag not in ALLERGENS:
                return "I can’t verify that exclusion. Which catalogue allergen should I avoid?"
            excluded.add(tag)
            q = q.replace(match[0], " ")
        veg = bool(
            re.search(r"\b(veg|vegetarian|jain)\b", q.replace("non-veg", "").replace("non veg", ""))
        ) or self.constraints.get("veg", False)
        jain = "jain" in q or self.constraints.get("jain", False)
        eta = re.search(r"(\d+)\s*min", q)
        limit = int(eta[1]) if eta else self.constraints.get("eta")
        if limit is not None and not 1 <= limit <= 240:
            return "What delivery time between 1 and 240 minutes works?"
        point = user.delivery_location
        if not point and user.city.title() in CENTRES:
            lat, lng = CENTRES[user.city.title()]
            point = {"lat": lat, "lng": lng}
        named = re.search(r"\bfrom (.+?)(?:,|$)", q)
        if named:
            # Dish words in a restaurant name are not requested ingredients.
            q = q[: named.start()] + " " + q[named.end() :]
        mild = any(w in q for w in ("mild", "less spicy", "not spicy", "kam teekha"))
        spicy = not mild and any(w in q for w in ("spicy", "teekha", "tikha", "hot"))
        cuisine = next(
            (
                c
                for c in ("south indian", "north indian", "chinese", "street food", "healthy", "seafood")
                if c in q
            ),
            None,
        )
        if re.search(r"\b(desserts?|sweet|meetha)\b", q):
            cuisine = "desserts"
        words = set(re.findall("[a-z]+", q)) & FOODS
        if not (
            words
            or "nonveg" in q
            or cuisine
            or spicy
            or mild
            or named
            or re.search(
                r"\b(vegetarian|veg|jain|lunch|dinner|breakfast|light|surprise|cheapest|quick|recommend)\b",
                q,
            )
        ):
            return "What dish or cuisine are you in the mood for?"
        filters = dict(
            max_price=remaining // qty,
            veg=True if veg else False if "nonveg" in q else None,
            min_spice_level=4 if spicy else None,
            delivery_location=point,
            max_eta_minutes=limit,
        )
        search = await call("search_restaurants", cuisine=cuisine, **filters)
        if search["status"] != "ok":
            return reason(search["status"])
        maximum = 2 if mild else 5
        if swap and ("less spicy" in q or "milder" in q):
            previous = await call("get_menu", restaurant_id=old["restaurant_id"])
            maximum = next(
                (d["spice_level"] - 1 for d in previous["dishes"] if d["id"] == old["dish_id"]), 0
            )
        candidates = []
        for restaurant in search["restaurants"]:
            if named and named[1].strip() != restaurant["name"].lower():
                continue
            menu = await call("get_menu", restaurant_id=restaurant["id"], **filters)
            for dish in menu["dishes"]:
                if not words <= set(dish["name"].lower().split()) or dish["spice_level"] > maximum:
                    continue
                if "nonveg" in q and dish["veg_type"] != "nonveg":
                    continue
                if excluded.intersection(dish["allergens"]) or (jain and not dish["jain_friendly"]):
                    continue
                if old and dish["id"] == old["dish_id"]:
                    continue
                score = dish["rating"]
                if "light" in q and any(w in dish["name"] for w in ("Salad", "Sprouts", "Idli", "Upma")):
                    score += 5
                if "cheapest" in q or "cheap" in q:
                    score = -dish["price"]
                if "quick" in q:
                    score = -(dish["delivery_eta_minutes"] or dish["prep_minutes"])
                candidates.append((score, restaurant, dish))
        if not candidates:
            return f"I couldn’t find a safe match in {user.city} within ₹{remaining:g} for {qty} portion(s). Would you like another dish?"
        _, restaurant, dish = await choose(text, candidates)
        if old:
            r = await call(
                "swap_item", dish_id=old["dish_id"], replacement_id=dish["id"], revision=cart["revision"]
            )
        else:
            r = await call("add_to_cart", dish_id=dish["id"], quantity=qty)
        if r["status"] != "ok":
            return reason(r["status"])
        self.constraints = dict(cap=cap, excluded=excluded, veg=veg, jain=jain, eta=limit)
        timing = (
            f" · ~{dish['delivery_eta_minutes']} min"
            + (" from city centre" if not user.delivery_location else "")
            if point
            else ""
        )
        return (
            f"{restaurant['name']} · ★ {dish['rating']} · Spice {dish['spice_level']}/5{timing}\n"
            + await self.preview(call)
        )
