import json
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date, timedelta, datetime, timezone
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.parse import urlencode, urlparse
from urllib.error import HTTPError, URLError
from threading import Lock
import re
import os
import hmac
import secrets
import time
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Header, Response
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


app = FastAPI(title="RuokaTutka",version="1.3.0",lifespan=lifespan)


@app.get("/")
def index():
    return FileResponse(Path(__file__).parent/"templates"/"index.html",headers={"Cache-Control":"no-cache"})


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
def compare(week:str, response:Response, demo:bool=False, x_price_access:str=Header(default=""), x_price_session:str=Header(default="")):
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
        if az_authorized(x_price_access,x_price_session):
            response.headers["Cache-Control"]="no-store"
            prices += az_selected(x_price_session)
    # Chain estimates and individual locations are distinct. Never mix two
    # branches into a purported one-store basket.
    return basket_comparison(items, prices, demo)


def basket_comparison(items, prices, demo=False):
    index=defaultdict(list)
    for r in prices:
        index[(r["product_key"],r["unit"])].append(r)
    totals={store:0 for store in STORES}
    missing={store:[] for store in STORES}
    locations={store:set() for store in STORES}
    unknown={store:False for store in STORES}
    split=defaultdict(list)
    branches={}
    unmatched=[]
    details=[]
    split_cents=0
    confirmed_count=0
    def choice_for(item,offer):
        packages=int((Decimal(str(item["amount"]))/Decimal(str(offer["amount"]))).to_integral_value(rounding=ROUND_CEILING))
        cents=packages*offer["price_cents"]
        return {**offer_dict(offer),"stockState":offer.get("stockState") or ("in_stock" if demo else "unknown"),"product":item["product"],"packages":packages,"total":cents/100,"cents":cents}
    def rank(c):
        return c["cents"],c.get("stockState")=="unknown",STORES.index(c["store"])
    def place(c):
        if c.get("location_id") is not None:
            return c["source"]+":"+str(c["location_id"])
        return "chain:"+c["store"]
    for item in items:
        choices=[choice_for(item,r) for r in index.get((item["product_key"],item["unit"]),[]) if r.get("store") in STORES]
        # At most one selected price per branch for a given ingredient; current
        # manual/OFF offers remain chain-level alternatives, not branch prices.
        by_place={}
        for c in sorted(choices,key=rank):
            by_place.setdefault(place(c),c)
        choices=list(by_place.values())
        for key,c in by_place.items():
            b=branches.setdefault(key,{"id":key,"store":c["store"],"label":c.get("location") or c.get("retailer") or c["store"],
                "total_cents":0,"items":set(),"unknown_stock":False,"specific":not key.startswith("chain:")})
            b["total_cents"]+=c["cents"]
            b["items"].add(item["id"])
            b["unknown_stock"]|=c.get("stockState")=="unknown"
        for store in STORES:
            option=min((c for c in choices if c["store"]==store),key=rank,default=None)
            if option is None:
                missing[store].append(item["product"])
                continue
            totals[store]+=option["cents"]
            locations[store].add(place(option))
            unknown[store]|=option.get("stockState")=="unknown"
        best=min(choices,key=rank,default=None)
        if best:
            split[place(best)].append(best)
            split_cents+=best["cents"]
            confirmed_count+=best.get("stockState")!="unknown"
        else:
            unmatched.append(item["product"])
        details.append({"item_id":item["id"],"product":item["product"],"amount":item["amount"],"unit":item["unit"],"options":sorted(choices,key=rank),"best":best})
    stores=[{"store":s,"total":totals[s]/100,"complete":bool(items) and not missing[s],"missing":missing[s],"multiple_locations":len(locations[s])>1,"unknown_stock":unknown[s]} for s in STORES]
    branch_rows=[]
    for b in branches.values():
        missing_names=[i["product"] for i in items if i["id"] not in b["items"]]
        branch_rows.append({k:v for k,v in b.items() if k not in ("total_cents","items")}|
            {"total":b["total_cents"]/100,"missing":missing_names,"complete":bool(items) and not missing_names,"priced_count":len(b["items"])})
    branch_rows.sort(key=lambda b:(not b["complete"],-b["priced_count"],b["total"],b["label"]))
    # Manual chain prices and demo baskets are indicative, not a confirmed physical branch.
    best=min((b for b in branch_rows if b["complete"] and not b["unknown_stock"] and (b["specific"] or demo)),key=lambda b:b["total"],default=None)
    if best:
        best_store={"store":best["store"],"label":best["label"],"total":best["total"],"complete":True}
    else:
        best_store=None
    savings=None
    if best and not unmatched and confirmed_count==len(items):
        # Exclude non-branch manual estimates from claim of real savings.
        if demo or all(c.get("location_id") is not None for group in split.values() for c in group):
            savings=round(best["total"]-split_cents/100,2)
    return {"stores":stores,"branches":branch_rows,"best_store":best_store,
        "split_total":split_cents/100,"split":dict(split),"unmatched":unmatched,"savings":savings,
        "details":details,"item_count":len(items),"priced_count":len(items)-len(unmatched),
        "confirmed_count":confirmed_count,"demo":demo,"max_age_days":MAX_PRICE_AGE}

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

# AZ Labs: shopper-initiated only, protected with separate app access code.
# No line-item price archive: prices live in a short-lived, per-browser session.
AZ_API="https://azlabs.ai/api/v1/grocery/"
AZ_TTL=1800
AZ_LOCK=Lock()
AZ_SESSIONS={}
AZ_ATTEMPTS=[]
AZ_STORES={"fi_prisma":"S-ryhmä","fi_smarket":"S-ryhmä","fi_s_market":"S-ryhmä",
           "fi_alepa":"S-ryhmä","fi_sale":"S-ryhmä","fi_kcitymarket":"K-ryhmä",
           "fi_ksupermarket":"K-ryhmä","fi_kmarket":"K-ryhmä","fi_lidl":"Lidl"}


def az_authorized(access,session):
    expected=os.getenv("PRICE_ACCESS_CODE","")
    return bool(expected and os.getenv("AZLABS_API_KEY") and isinstance(access,str)
                and hmac.compare_digest(access.encode(),expected.encode())
                and isinstance(session,str) and re.fullmatch(r"[a-f0-9]{32,64}",session))


def az_require(access,session):
    if not os.getenv("AZLABS_API_KEY") or not os.getenv("PRICE_ACCESS_CODE"):
        raise HTTPException(503,"AZ Labs -hintalähdettä ei ole määritetty palvelimelle.")
    if not az_authorized(access,session):
        raise HTTPException(403,"Anna RuokaTutkan hintahaun käyttökoodi.")


def az_session(session):
    now=time.monotonic()
    for key in list(AZ_SESSIONS):
        if now-AZ_SESSIONS[key]["t"]>=AZ_TTL:
            del AZ_SESSIONS[key]
    if session not in AZ_SESSIONS:
        if len(AZ_SESSIONS)>=20:
            del AZ_SESSIONS[min(AZ_SESSIONS,key=lambda k:AZ_SESSIONS[k]["t"])]
        AZ_SESSIONS[session]={"t":now,"results":{},"selected":{}}
    state=AZ_SESSIONS[session]
    for group in ("results","selected"):
        for key in list(state[group]):
            if now-state[group][key][0]>=AZ_TTL:
                del state[group][key]
    state["t"]=now
    return state


def az_selected(session):
    with AZ_LOCK:
        return [r for _,r in az_session(session)["selected"].values() if az_time_fresh(r["fetchedAt"])]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def az_request(endpoint,params):
    # Fixed upstream, no redirects forwarding the Authorization header.
    req=Request(AZ_API+endpoint+"?"+urlencode(params),headers={
        "Authorization":"Bearer "+os.environ["AZLABS_API_KEY"],
        "X-AZLabs-Client":"direct","Accept":"application/json"})
    try:
        with build_opener(NoRedirect()).open(req,timeout=25) as res:
            data=json.loads(res.read(2_000_000))
        if not isinstance(data,dict):
            raise ValueError()
        return data
    except HTTPError as exc:
        msg={401:"AZ Labs hylkäsi API-avaimen.",403:"AZ Labs -tilillä ei ole oikeutta tähän hakuun.",
             429:"AZ Labsin hakukiintiö tai nopeusraja täyttyi. Odota ennen uutta hakua."}
        raise HTTPException(exc.code if exc.code in (403,429) else 502,msg.get(exc.code,"AZ Labs ei juuri nyt vastaa."))
    except (URLError,TimeoutError,ValueError,OSError):
        raise HTTPException(502,"AZ Labs -hintalähteeseen ei saatu yhteyttä.")


def az_pack(size):
    # Accept only explicitly stated simple whole packages, never multipacks/approximate weights.
    m=re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*(kg|g|ml|dl|l|kpl|pcs|pieces|st|stk)\s*",str(size or ""),re.I)
    if not m:
        return None
    qty=Decimal(m[1].replace(",","."))
    unit=m[2].lower()
    unit="kpl" if unit in ("pcs","pieces","st","stk") else unit
    if not 0<qty<=1000000 or (unit=="kpl" and qty!=int(qty)):
        return None
    return normalize(qty,unit)


def az_time_fresh(value):
    try:
        stamp=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        if stamp.tzinfo is None:
            return False
        return 0<=(datetime.now(timezone.utc)-stamp).total_seconds()<=86400
    except (ValueError,TypeError):
        return False


def az_link(value):
    if not isinstance(value,str):
        return ""
    if value.startswith("/go/"):
        value="https://azlabs.ai"+value
    try:
        u=urlparse(value)
        return value if u.scheme=="https" and u.hostname and not u.username and not u.password else ""
    except ValueError:
        return ""


def az_offer(raw,match,payload):
    try:
        slug=raw.get("store")
        if slug not in AZ_STORES or slug in (payload.get("errors") or {}):
            return None
        name=raw.get("name") or match.get("name")
        size=raw.get("size") or match.get("size")
        pack=az_pack(size)
        price=Decimal(str(raw.get("price")))
        fetched=raw.get("fetchedAt") or payload.get("fetchedAt")
        observed=raw.get("priceObservedAt") or raw.get("observedAt")
        stock=raw.get("stockState") or "unknown"
        if (not name or not pack or not price.is_finite() or not Decimal(".01")<=price<=100000
                or price*100!=int(price*100) or not az_time_fresh(fetched)
                or stock not in ("in_stock","unknown") or raw.get("cacheStatus")=="stale"
                or raw.get("locationStatus")=="fallback_rejected"
                or raw.get("sourceKind") not in ("catalogue","promotion")
                or (observed and not fresh(str(observed)[:10]))
                or raw.get("offerTerms")):
            return None
        location=raw.get("priceLocation") or (payload.get("pricedAt") or {}).get(slug)
        if not location:
            return None
        amount,unit=pack
        # Preserve provider metadata and source links; an unknown stock state is an estimate only.
        row=dict(store=AZ_STORES[slug],retailer=str(raw.get("storeName") or slug),
                 matched_product=str(name),size=str(size),amount=float(amount),unit=unit,
                 price_cents=int(price*100),source="azlabs",observed_date=str(observed)[:10] if observed else None,
                 location=str(location) if isinstance(location,str) else json.dumps(location,ensure_ascii=False),
                 location_id="az:"+slug+":"+str(raw.get("branchId") or location),
                 stockState=stock,fetchedAt=fetched,observedAt=raw.get("observedAt"),
                 priceObservedAt=raw.get("priceObservedAt"),pricedAt=(payload.get("pricedAt") or {}).get(slug),
                 priceLocation=raw.get("priceLocation"),branchId=raw.get("branchId"),
                 sourceAttribution=raw.get("sourceAttribution") or payload.get("sourceAttribution"),
                 sourceKind=raw.get("sourceKind"),priceChannel=raw.get("priceChannel"),
                 cacheStatus=raw.get("cacheStatus"),locationStatus=raw.get("locationStatus") or (payload.get("locationStatus") or {}).get(slug),url=az_link(raw.get("url")),
                 retailerUrl=az_link(raw.get("retailerUrl")))
        return row
    except (ValueError,TypeError,ArithmeticError,AttributeError):
        return None


class AZSearch(BaseModel):
    week:str
    item_id:int
    query:str=Field(min_length=2,max_length=80)


class AZSelect(BaseModel):
    week:str
    item_id:int
    candidate:str=Field(pattern=r"^[a-f0-9]{32}$")


@app.get("/api/azlabs/status")
def az_status():
    return {"configured":bool(os.getenv("AZLABS_API_KEY") and os.getenv("PRICE_ACCESS_CODE")),
            "daily_limit":50,"monthly_limit":250,"session_minutes":AZ_TTL//60}


@app.get("/api/azlabs/quota")
def az_quota(response:Response,x_price_access:str=Header(default=""),x_price_session:str=Header(default="")):
    az_require(x_price_access,x_price_session)
    response.headers["Cache-Control"]="no-store"
    with AZ_LOCK:
        now=time.time()
        daily=sum(t>=now-86400 for t in AZ_ATTEMPTS)
        monthly=sum(t>=now-31*86400 for t in AZ_ATTEMPTS)
    return {"local_daily_remaining":max(0,50-daily),"local_monthly_remaining":max(0,250-monthly),
            "note":"Paikallinen arvio. AZ Labsin oma kiintiö on määräävä."}


@app.get("/api/azlabs/stores")
def az_stores(response:Response,x_price_access:str=Header(default=""),x_price_session:str=Header(default="")):
    az_require(x_price_access,x_price_session)
    response.headers["Cache-Control"]="no-store"
    data=az_request("stores",{"country":"FI"})
    return {"plan":data.get("plan"),"retailers":[{"id":r.get("id"),"name":r.get("name"),
               "includedInPlan":r.get("includedInPlan"),"readiness":(r.get("coverage") or {}).get("readiness")}
               for r in data.get("retailers",[]) if isinstance(r,dict)]}


@app.post("/api/azlabs/search")
def az_search(search:AZSearch,response:Response,x_price_access:str=Header(default=""),x_price_session:str=Header(default="")):
    az_require(x_price_access,x_price_session)
    response.headers["Cache-Control"]="no-store"
    week=validate_week(search.week)
    with db() as conn:
        item=conn.execute("SELECT * FROM shopping_list WHERE week=? AND id=?",(week,search.item_id)).fetchone()
    if not item:
        raise HTTPException(404,"Ostoslistan tuotetta ei löydy.")
    q=" ".join(search.query.split())
    if len(q)<2:
        raise HTTPException(422,"Anna tuotteen nimi.")
    with AZ_LOCK:
        now=time.time()
        AZ_ATTEMPTS[:]=[t for t in AZ_ATTEMPTS if now-t<31*86400]
        if len(AZ_ATTEMPTS)>=250 or sum(t>=now-86400 for t in AZ_ATTEMPTS)>=50:
            raise HTTPException(429,"RuokaTutkan maksuton hakuraja on täynnä.")
        if AZ_ATTEMPTS and now-AZ_ATTEMPTS[-1]<2:
            raise HTTPException(429,"Odota hetki ennen seuraavaa hakua.")
        AZ_ATTEMPTS.append(now)
    payload=az_request("compare",{"q":q,"country":"FI","recovery":"false"})
    if payload.get("currency")!="EUR" or str(payload.get("country","FI")).upper()!="FI":
        raise HTTPException(502,"AZ Labs ei palauttanut Suomen eurohintoja.")
    raw_rows=[]
    for match in payload.get("matches") or []:
        if isinstance(match,dict):
            raw_rows.extend((raw,match) for raw in match.get("offers",[]) if isinstance(raw,dict))
    for group in (payload.get("unmatched") or {}).values():
        raw_rows.extend((raw,{}) for raw in group if isinstance(raw,dict))
    rows=[]
    seen=set()
    with AZ_LOCK:
        state=az_session(x_price_session)
        # Replace only this ingredient's candidates; other batch rows stay selectable.
        for cid,(_,binding) in list(state["results"].items()):
            if binding[:2]==(week,item["id"]):
                del state["results"][cid]
        for raw,match in raw_rows:
            r=az_offer(raw,match,payload)
            if not r or r["unit"]!=item["unit"]:
                continue
            key=(r["retailer"],r["matched_product"],r["amount"],r["price_cents"],r["location"])
            if key in seen:
                continue
            seen.add(key)
            cid=secrets.token_hex(16)
            r.update(product=item["product"],product_key=item["product_key"],candidate=cid)
            if len(state["results"])>=1000:
                state["results"].pop(next(iter(state["results"])))
            state["results"][cid]=(time.monotonic(),(week,item["id"],r))
            rows.append(offer_dict(r))
            if len(rows)>=40:
                break
    rows.sort(key=lambda r:(Decimal(str(item["amount"]))/Decimal(str(r["amount"]))).to_integral_value(rounding=ROUND_CEILING)*Decimal(str(r["price"])))
    return {"items":rows,"stores":payload.get("stores",[]),"failed_stores":list((payload.get("errors") or {}).keys()),
            "session_minutes":AZ_TTL//60}


@app.put("/api/azlabs/select")
def az_select(selection:AZSelect,response:Response,x_price_access:str=Header(default=""),x_price_session:str=Header(default="")):
    az_require(x_price_access,x_price_session)
    response.headers["Cache-Control"]="no-store"
    week=validate_week(selection.week)
    with db() as conn:
        item=conn.execute("SELECT * FROM shopping_list WHERE week=? AND id=?",(week,selection.item_id)).fetchone()
    with AZ_LOCK:
        state=az_session(x_price_session)
        found=state["results"].get(selection.candidate)
        if not item or not found or found[1][:2]!=(week,selection.item_id):
            raise HTTPException(404,"Tee hintahaku uudelleen.")
        stamp,(_,_,r)=found
        if r["product_key"]!=item["product_key"] or r["unit"]!=item["unit"] or not az_time_fresh(r["fetchedAt"]):
            raise HTTPException(422,"Tuotteen tiedot muuttuivat tai hinta vanheni.")
        if len(state["selected"])>=200:
            state["selected"].pop(next(iter(state["selected"])))
        state["selected"][(r["location_id"],r["product_key"],r["unit"])]=(stamp,dict(r))
    return {"ok":True}


@app.delete("/api/azlabs/session")
def az_clear(x_price_access:str=Header(default=""),x_price_session:str=Header(default="")):
    az_require(x_price_access,x_price_session)
    with AZ_LOCK:
        AZ_SESSIONS.pop(x_price_session,None)
    return {"ok":True}
