import json
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date, timedelta
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from threading import Lock
import re
import time
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

from database import db, init_db, STORES, DEPARTMENTS

Unit = Literal["g","kg","ml","l","dl","kpl"]
Department = Literal["Hevi","Liha/Kana","Maito","Kuiva-aineet","Kala","Muut"]
Store = Literal["S-ryhmä","K-ryhmä","Lidl"]


class Ingredient(BaseModel):
    product: str = Field(min_length=1,max_length=100)
    amount: Decimal = Field(ge=Decimal("0.001"),le=1000000,max_digits=12,decimal_places=3)
    unit: Unit
    department: Department

    @field_validator("product",mode="before")
    @classmethod
    def clean(cls,v):
        return " ".join(v.split()) if isinstance(v,str) else v


class Recipe(BaseModel):
    name: str = Field(min_length=1,max_length=100)
    category: str = Field(min_length=1,max_length=50)
    ingredients: list[Ingredient] = Field(min_length=1,max_length=100)

    @field_validator("name","category",mode="before")
    @classmethod
    def clean(cls,v):
        return " ".join(v.split()) if isinstance(v,str) else v


class Meal(BaseModel):
    week: str
    day: int = Field(ge=0,le=6)
    recipe_id: int | None = None


class CheckItem(BaseModel):
    checked: bool


class Offer(BaseModel):
    store: Store
    product: str = Field(min_length=1,max_length=100)
    amount: Decimal = Field(ge=Decimal("0.001"),le=1000000,max_digits=12,decimal_places=3)
    unit: Unit
    price: Decimal = Field(ge=Decimal("0.01"),le=100000,decimal_places=2)

    @field_validator("product",mode="before")
    @classmethod
    def clean(cls,v):
        return " ".join(v.split()) if isinstance(v,str) else v


def validate_week(week):
    try:
        year, number = week.split("-W")
        iso = date.fromisocalendar(int(year),int(number),1).isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    except (ValueError,TypeError,OverflowError):
        raise HTTPException(400,"Virheellinen viikko")


def normalize(amount,unit):
    factor, base = {"kg":(1000,"g"),"l":(1000,"ml"),"dl":(100,"ml")}.get(unit,(1,unit))
    return Decimal(str(amount))*factor,base


def regenerate(conn,week):
    combined = {}
    for row in conn.execute("""SELECT r.ingredients FROM meal_plan m
        JOIN recipes r ON r.id=m.recipe_id WHERE m.week=? ORDER BY m.day""",(week,)):
        for item in json.loads(row["ingredients"]):
            a,u = normalize(item["amount"],item["unit"])
            name = " ".join(item["product"].split())
            key = (name.casefold(),u)
            if key not in combined:
                combined[key] = [name,Decimal(0),item["department"]]
            combined[key][1] += a
    old = {(r["product_key"],r["unit"]):r for r in conn.execute(
        "SELECT * FROM shopping_list WHERE week=?",(week,))}
    for key,row in old.items():
        if key not in combined:
            conn.execute("DELETE FROM shopping_list WHERE id=?",(row["id"],))
    for (key,unit),(name,amount,department) in combined.items():
        conn.execute("""INSERT INTO shopping_list(week,product,product_key,amount,unit,department)
            VALUES(?,?,?,?,?,?) ON CONFLICT(week,product_key,unit) DO UPDATE SET
            product=excluded.product, department=excluded.department,
            checked=CASE WHEN amount=excluded.amount THEN checked ELSE 0 END,
            amount=excluded.amount""",(week,name,key,float(amount),unit,department))


@asynccontextmanager
async def lifespan(app):
    init_db()
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for r in conn.execute("SELECT DISTINCT week FROM meal_plan").fetchall():
            regenerate(conn,r["week"])
    yield


app = FastAPI(title="RuokaTutka",version="1.1.0",lifespan=lifespan)


@app.get("/")
def index():
    return FileResponse(Path(__file__).parent/"templates"/"index.html")


@app.get("/health")
def health():
    return {"status":"ok"}


@app.get("/api/recipes")
def recipes():
    with db() as conn:
        return [{**dict(r),"ingredients":json.loads(r["ingredients"])}
                for r in conn.execute("SELECT * FROM recipes ORDER BY name")]


def payload(recipe):
    return recipe.name,recipe.category,json.dumps(
        [i.model_dump(mode="json") for i in recipe.ingredients],ensure_ascii=False)


@app.post("/api/recipes",status_code=201)
def add_recipe(recipe:Recipe):
    with db() as conn:
        return {"id":conn.execute("INSERT INTO recipes(name,category,ingredients) VALUES(?,?,?)",payload(recipe)).lastrowid}


@app.put("/api/recipes/{recipe_id}")
def edit_recipe(recipe_id:int,recipe:Recipe):
    with db() as conn:
        if not conn.execute("UPDATE recipes SET name=?,category=?,ingredients=? WHERE id=?",(*payload(recipe),recipe_id)).rowcount:
            raise HTTPException(404,"Reseptiä ei löydy")
        for r in conn.execute("SELECT DISTINCT week FROM meal_plan WHERE recipe_id=?",(recipe_id,)).fetchall():
            regenerate(conn,r["week"])
    return {"ok":True}


@app.delete("/api/recipes/{recipe_id}")
def delete_recipe(recipe_id:int):
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        weeks=conn.execute("SELECT DISTINCT week FROM meal_plan WHERE recipe_id=?",(recipe_id,)).fetchall()
        if not conn.execute("DELETE FROM recipes WHERE id=?",(recipe_id,)).rowcount:
            raise HTTPException(404,"Reseptiä ei löydy")
        for r in weeks:
            regenerate(conn,r["week"])
    return {"ok":True}


@app.get("/api/meal-plan/{week}")
def meals(week:str):
    week=validate_week(week)
    with db() as conn:
        return [dict(r) for r in conn.execute("""SELECT m.day,m.recipe_id,r.name
            FROM meal_plan m JOIN recipes r ON r.id=m.recipe_id WHERE m.week=? ORDER BY m.day""",(week,))]


@app.put("/api/meal-plan")
def set_meal(meal:Meal):
    week=validate_week(meal.week)
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if meal.recipe_id is None:
            conn.execute("DELETE FROM meal_plan WHERE week=? AND day=?",(week,meal.day))
        else:
            if not conn.execute("SELECT 1 FROM recipes WHERE id=?",(meal.recipe_id,)).fetchone():
                raise HTTPException(404,"Reseptiä ei löydy")
            conn.execute("""INSERT INTO meal_plan VALUES(?,?,?) ON CONFLICT(week,day)
                DO UPDATE SET recipe_id=excluded.recipe_id""",(week,meal.day,meal.recipe_id))
        regenerate(conn,week)
    return {"ok":True}


@app.get("/api/shopping-list/{week}")
def shopping(week:str):
    week=validate_week(week)
    with db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM shopping_list WHERE week=? ORDER BY department,product",(week,))]


@app.post("/api/shopping-list/{week}/generate")
def generate(week:str):
    week=validate_week(week)
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        regenerate(conn,week)
    return shopping(week)


@app.patch("/api/shopping-list/item/{item_id}")
def check(item_id:int,item:CheckItem):
    with db() as conn:
        if not conn.execute("UPDATE shopping_list SET checked=? WHERE id=?",(int(item.checked),item_id)).rowcount:
            raise HTTPException(404,"Tuotetta ei löydy")
    return {"ok":True}


def offer_dict(row):
    r=dict(row)
    r["price"]=r.pop("price_cents")/100
    r["unit_price"]=round(r["price"]/r["amount"]*(1000 if r["unit"] in ("g","ml") else 1),2)
    r["price_unit"]={"g":"kg","ml":"l","kpl":"kpl"}[r["unit"]]
    return r


@app.get("/api/offers")
def offers():
    with db() as conn:
        rows=[dict(r) for r in conn.execute("SELECT * FROM offers ORDER BY product,store")]
        rows += [{**dict(r),"source":"open_prices"} for r in conn.execute("SELECT * FROM open_prices ORDER BY product,store")]
        return [{**offer_dict(r),"fresh":fresh(r.get("observed_date"))} for r in rows]


@app.put("/api/offers")
def save_offer(offer:Offer):
    amount,unit=normalize(offer.amount,offer.unit)
    with db() as conn:
        conn.execute("""INSERT INTO offers(store,product,product_key,amount,unit,price_cents,source,observed_date)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(store,product_key,unit) DO UPDATE SET
            product=excluded.product,amount=excluded.amount,price_cents=excluded.price_cents,source=excluded.source,
            observed_date=excluded.observed_date""",
            (offer.store,offer.product,offer.product.casefold(),float(amount),unit,int(offer.price*100),"manual",date.today().isoformat()))
    return {"ok":True}


@app.get("/api/compare/{week}")
def compare(week:str, demo:bool=False):
    week=validate_week(week)
    with db() as conn:
        conn.execute("BEGIN")
        items=conn.execute("SELECT * FROM shopping_list WHERE week=?",(week,)).fetchall()
        prices=[dict(r) for r in conn.execute("SELECT * FROM offers")]
        observations=[{**dict(r),"source":"open_prices"} for r in conn.execute("SELECT * FROM open_prices")]
    if demo:
        prices=[r for r in prices if r["source"]=="demo"]
    else:
        # Never silently include example or expired observations in a real basket.
        prices=[r for r in prices+observations if r["source"]!="demo" and fresh(r.get("observed_date"))]
        prices.sort(key=lambda r:(r["observed_date"],r["source"]=="manual"))
    index={(r["store"],r["product_key"],r["unit"]):r for r in prices}
    totals={store:0 for store in STORES}
    missing={store:[] for store in STORES}
    split=defaultdict(list)
    unmatched=[]
    details=[]
    split_cents=0
    locations={store:set() for store in STORES}
    for item in items:
        choices=[]
        for store in STORES:
            offer=index.get((store,item["product_key"],item["unit"]))
            if offer is None:
                missing[store].append(item["product"])
                continue
            packages=int((Decimal(str(item["amount"]))/Decimal(str(offer["amount"]))).to_integral_value(rounding=ROUND_CEILING))
            cents=packages*offer["price_cents"]
            totals[store]+=cents
            if offer.get("location_id"):
                locations[store].add(offer["location_id"])
            choice={**offer_dict(offer),"product":item["product"],"packages":packages,"total":cents/100,"cents":cents}
            choices.append(choice)
        best=min(choices,key=lambda c:(c["cents"],STORES.index(c["store"])),default=None)
        if best:
            split[best["store"]].append(best)
            split_cents+=best["cents"]
        else:
            unmatched.append(item["product"])
        details.append({"product":item["product"],"amount":item["amount"],"unit":item["unit"],"options":choices,"best":best})
    stores=[{"store":s,"total":totals[s]/100,"complete":bool(items) and not missing[s],"missing":missing[s],"multiple_locations":len(locations[s])>1} for s in STORES]
    best=min((s for s in STORES if items and not missing[s] and len(locations[s])<=1),key=lambda s:totals[s],default=None)
    return {"stores":stores,"best_store":next((s for s in stores if s["store"]==best),None),
        "split_total":split_cents/100,"split":dict(split),"unmatched":unmatched,
        "savings":(totals[best]-split_cents)/100 if best and not unmatched else None,
        "details":details,"item_count":len(items),"demo":demo,"max_age_days":MAX_PRICE_AGE}

# Open Food Facts Open Prices: user-triggered, publicly available observations.
# Source: https://prices.openfoodfacts.org/ — ODbL.
MAX_PRICE_AGE=14
PRICE_API="https://prices.openfoodfacts.org/api/v1/prices"
PRICE_CACHE={}
PRICE_LOCK=Lock()
LAST_REQUEST=0.0


def fresh(value):
    try:
        age=(date.today()-date.fromisoformat(value)).days
        return 0<=age<=MAX_PRICE_AGE
    except (ValueError,TypeError):
        return False


def chain(location):
    # Use explicit shop/brand names, never infer from a city or product name.
    for value in (location.get("osm_brand"),location.get("osm_name")):
        name=str(value or "").casefold().strip()
        for store,pattern in (
            ("S-ryhmä",r"^(prisma|s[ -]?market|alepa|sale|s[ -]?kaupat)(?:\b|$)"),
            ("K-ryhmä",r"^k[ -]?(citymarket|supermarket|market|ruoka)(?:\b|$)"),
            ("Lidl",r"^lidl(?:\b|$)")):
            if re.match(pattern,name):
                return store
    return None


def observation(raw,barcode):
    try:
        p=raw.get("product") or {}
        loc=raw.get("location") or {}
        if (str(raw.get("product_code"))!=barcode or raw.get("type")!="PRODUCT"
                or raw.get("currency")!="EUR" or str(loc.get("osm_address_country_code","")).upper()!="FI"
                or not fresh(raw.get("date")) or raw.get("duplicate_of") is not None
                or raw.get("price_is_discounted") or raw.get("price_per") not in (None,"","UNIT")):
            return None
        store=chain(loc)
        if not store or not loc.get("id") or not raw.get("id"):
            return None
        unit=p.get("product_quantity_unit")
        # Unit counts must be explicit, not guessed from the package price.
        unit={"cl":"dl","pieces":"kpl","piece":"kpl","unit":"kpl"}.get(unit,unit)
        qty=Decimal(str(p.get("product_quantity")))
        if p.get("product_quantity_unit")=="cl":
            qty/=10
        if unit not in ("g","kg","ml","l","dl","kpl") or not qty.is_finite() or not 0<qty<=1000000:
            return None
        qty,unit=normalize(qty,unit)
        price=Decimal(str(raw.get("price")))
        if not price.is_finite() or not Decimal("0.01")<=price<=100000 or price*100!=int(price*100):
            return None
        name=str(p.get("product_name") or raw.get("product_name") or "")[:200]
        if not name:
            return None
        location=" / ".join(str(x) for x in (loc.get("osm_name") or loc.get("osm_brand"),loc.get("osm_address_city"),loc.get("osm_address_postcode")) if x)[:250]
        return dict(store=store,barcode=barcode,location_id=int(loc["id"]),location=location,
                    matched_product=name,amount=float(qty),unit=unit,price_cents=int(price*100),
                    price=float(price),observed_date=raw["date"],observation_id=int(raw["id"]),
                    source="open_prices",source_url=PRICE_API+"/"+str(int(raw["id"])))
    except (ValueError,TypeError,ArithmeticError,KeyError):
        return None


def lookup_open_prices(barcode):
    global LAST_REQUEST
    with PRICE_LOCK:
        cached=PRICE_CACHE.get(barcode)
        if cached and time.monotonic()-cached[0]<900:
            return cached[1]
        if time.monotonic()-LAST_REQUEST<1:
            raise HTTPException(429,"Odota hetki ennen seuraavaa hintahakua.")
        LAST_REQUEST=time.monotonic()
        query=urlencode({"product_code":barcode,"currency":"EUR","location__osm_address_country_code":"FI",
                         "date__gte":(date.today()-timedelta(days=MAX_PRICE_AGE)).isoformat(),
                         "order_by":"-date","size":50})
        try:
            request=Request(PRICE_API+"?"+query,headers={"User-Agent":"RuokaTutka/1.1 (https://github.com/samisihvonen/ruokatutka-mvp)","Accept":"application/json"})
            with urlopen(request,timeout=10) as response:
                payload=json.loads(response.read(2_000_000))
            if not isinstance(payload.get("items"),list):
                raise ValueError("Invalid response")
        except HTTPError as exc:
            raise HTTPException(503 if exc.code==429 else 502,"Hintalähde ei juuri nyt vastaa. Aiemmat hinnat säilyvät.")
        except (URLError,TimeoutError,ValueError,OSError):
            raise HTTPException(502,"Hintalähteeseen ei saatu yhteyttä. Aiemmat hinnat säilyvät.")
        rows=[r for raw in payload["items"] if isinstance(raw,dict) and (r:=observation(raw,barcode))]
        latest={}
        for r in sorted(rows,key=lambda x:(x["observed_date"],x["observation_id"]),reverse=True):
            latest.setdefault(r["location_id"],r)
        rows=list(latest.values())
        if len(PRICE_CACHE)>=100:
            PRICE_CACHE.pop(next(iter(PRICE_CACHE)))
        PRICE_CACHE[barcode]=(time.monotonic(),rows)
        return rows




class PriceSelection(BaseModel):
    barcode:str=Field(pattern=r"^[0-9]{8,14}$")
    observation_id:int=Field(gt=0)
    product:str=Field(min_length=1,max_length=100)
    unit:Unit


@app.get("/api/open-prices")
def search_prices(barcode:str):
    if not re.fullmatch(r"[0-9]{8,14}",barcode):
        raise HTTPException(422,"Anna 8–14 numeron viivakoodi.")
    return {"items":lookup_open_prices(barcode),"max_age_days":MAX_PRICE_AGE,"source":"Open Food Facts Open Prices","license":"ODbL"}


def save_observation(conn,product,r):
    conn.execute("""INSERT INTO open_prices(store,product,product_key,amount,unit,price_cents,barcode,
        location_id,location,observed_date,observation_id,matched_product) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(store,product_key,unit) DO UPDATE SET product=excluded.product,amount=excluded.amount,
        price_cents=excluded.price_cents,barcode=excluded.barcode,location_id=excluded.location_id,
        location=excluded.location,observed_date=excluded.observed_date,observation_id=excluded.observation_id,
        matched_product=excluded.matched_product""",
        (r["store"],product,product.casefold(),r["amount"],r["unit"],r["price_cents"],r["barcode"],
         r["location_id"],r["location"],r["observed_date"],r["observation_id"],r["matched_product"]))


@app.put("/api/open-prices")
def select_price(selection:PriceSelection):
    name=" ".join(selection.product.split())
    if not name:
        raise HTTPException(422,"Ainesosan nimi puuttuu.")
    r=next((x for x in lookup_open_prices(selection.barcode) if x["observation_id"]==selection.observation_id),None)
    if not r or not fresh(r.get("observed_date")):
        raise HTTPException(404,"Hintahavainto ei ole enää saatavilla. Hae uudelleen.")
    if normalize(1,selection.unit)[1]!=r["unit"]:
        raise HTTPException(422,"Tuotteen pakkausyksikkö ei vastaa ainesosan yksikköä.")
    with db() as conn:
        save_observation(conn,name,r)
    return {"ok":True}


@app.post("/api/open-prices/refresh")
def refresh_prices():
    with db() as conn:
        links=[dict(r) for r in conn.execute("SELECT * FROM open_prices ORDER BY id")]
    barcodes=list(dict.fromkeys(r["barcode"] for r in links))
    # Bound latency and upstream traffic, no periodic bulk scraping.
    if len(barcodes)>8:
        raise HTTPException(400,"Päivitä yli kahdeksan viivakoodia yksitellen hakutoiminnolla.")
    updated=0
    failed=[]
    for barcode in barcodes:
        try:
            time.sleep(1.05)
            candidates=lookup_open_prices(barcode)
        except HTTPException:
            failed.append(barcode)
            continue
        for link in (x for x in links if x["barcode"]==barcode):
            r=next((x for x in candidates if x["location_id"]==link["location_id"] and x["unit"]==link["unit"] and x["store"]==link["store"]),None)
            if r and r["observed_date"]>=link["observed_date"]:
                with db() as conn:
                    # Do not revert a binding changed during the network request.
                    current=conn.execute("SELECT barcode,location_id FROM open_prices WHERE id=?",(link["id"],)).fetchone()
                    if current and current["barcode"]==barcode and current["location_id"]==link["location_id"]:
                        save_observation(conn,link["product"],r)
                        updated+=1
    return {"updated":updated,"tracked":len(links),"failed":failed}


@app.get("/api/open-prices/export")
def export_prices():
    # Keep open licensed observations separately exportable; never export manual prices.
    with db() as conn:
        return {"source":"https://prices.openfoodfacts.org/","license":"ODbL",
                "items":[dict(r) for r in conn.execute("""SELECT store,barcode,location_id,location,
                    observed_date,observation_id,matched_product,amount,unit,price_cents FROM open_prices""")]}
