import json
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date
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


app = FastAPI(title="RuokaTutka",version="1.0.0",lifespan=lifespan)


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
        return [offer_dict(r) for r in conn.execute("SELECT * FROM offers ORDER BY product,store")]


@app.put("/api/offers")
def save_offer(offer:Offer):
    amount,unit=normalize(offer.amount,offer.unit)
    with db() as conn:
        conn.execute("""INSERT INTO offers(store,product,product_key,amount,unit,price_cents,source)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(store,product_key,unit) DO UPDATE SET
            product=excluded.product,amount=excluded.amount,price_cents=excluded.price_cents,source=excluded.source""",
            (offer.store,offer.product,offer.product.casefold(),float(amount),unit,int(offer.price*100),"manual"))
    return {"ok":True}


@app.get("/api/compare/{week}")
def compare(week:str):
    week=validate_week(week)
    with db() as conn:
        conn.execute("BEGIN")
        items=conn.execute("SELECT * FROM shopping_list WHERE week=?",(week,)).fetchall()
        prices=conn.execute("SELECT * FROM offers").fetchall()
    index={(r["store"],r["product_key"],r["unit"]):r for r in prices}
    totals={store:0 for store in STORES}
    missing={store:[] for store in STORES}
    split=defaultdict(list)
    unmatched=[]
    details=[]
    split_cents=0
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
            choice={**offer_dict(offer),"product":item["product"],"packages":packages,"total":cents/100,"cents":cents}
            choices.append(choice)
        best=min(choices,key=lambda c:(c["cents"],STORES.index(c["store"])),default=None)
        if best:
            split[best["store"]].append(best)
            split_cents+=best["cents"]
        else:
            unmatched.append(item["product"])
        details.append({"product":item["product"],"amount":item["amount"],"unit":item["unit"],"options":choices,"best":best})
    stores=[{"store":s,"total":totals[s]/100,"complete":bool(items) and not missing[s],"missing":missing[s]} for s in STORES]
    best=min((s for s in STORES if items and not missing[s]),key=lambda s:totals[s],default=None)
    return {"stores":stores,"best_store":next((s for s in stores if s["store"]==best),None),
        "split_total":split_cents/100,"split":dict(split),"unmatched":unmatched,
        "savings":(totals[best]-split_cents)/100 if best and not unmatched else None,
        "details":details,"item_count":len(items),"demo":any(r["source"]=="demo" for r in prices)}
