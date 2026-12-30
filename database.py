import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DB_PATH = os.getenv("DB_PATH", "ruokatutka.db")
STORES = ("S-ryhmä", "K-ryhmä", "Lidl")
DEPARTMENTS = ("Hevi", "Liha/Kana", "Maito", "Kuiva-aineet", "Kala", "Muut")
UNITS = ("g", "kg", "ml", "l", "dl", "kpl")


@contextmanager
def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def current_week():
    d = datetime.now(ZoneInfo("Europe/Helsinki")).isocalendar()
    return f"{d.year}-W{d.week:02d}"


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL,
            category TEXT NOT NULL, ingredients TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS meal_plan (
            week TEXT NOT NULL, day INTEGER NOT NULL CHECK(day BETWEEN 0 AND 6),
            recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            PRIMARY KEY(week, day)
        );
        CREATE TABLE IF NOT EXISTS offers (
            id INTEGER PRIMARY KEY, store TEXT NOT NULL,
            product TEXT NOT NULL, product_key TEXT NOT NULL,
            amount REAL NOT NULL, unit TEXT NOT NULL, price_cents INTEGER NOT NULL,
            source TEXT NOT NULL, UNIQUE(store, product_key, unit)
        );
        CREATE TABLE IF NOT EXISTS shopping_list (
            id INTEGER PRIMARY KEY, week TEXT NOT NULL,
            product TEXT NOT NULL, product_key TEXT NOT NULL,
            amount REAL NOT NULL, unit TEXT NOT NULL, department TEXT NOT NULL,
            checked INTEGER NOT NULL DEFAULT 0, UNIQUE(week, product_key, unit)
        );
        """)
        conn.execute("BEGIN IMMEDIATE")
        # Forward-compatible migration; preserves existing recipes and prices.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(offers)")}
        if "observed_date" not in columns:
            conn.execute("ALTER TABLE offers ADD COLUMN observed_date TEXT")
        conn.execute("""CREATE TABLE IF NOT EXISTS open_prices (
            id INTEGER PRIMARY KEY, store TEXT NOT NULL, product TEXT NOT NULL,
            product_key TEXT NOT NULL, amount REAL NOT NULL, unit TEXT NOT NULL,
            price_cents INTEGER NOT NULL, barcode TEXT NOT NULL,
            location_id INTEGER NOT NULL, location TEXT NOT NULL,
            observed_date TEXT NOT NULL, observation_id INTEGER NOT NULL,
            matched_product TEXT NOT NULL,
            UNIQUE(store,product_key,unit)
        )""")
        if conn.execute("PRAGMA user_version").fetchone()[0]:
            return
        recipes = [
            ("Makaronilaatikko", "Kotiruoka", [("Makaroni",400,"g","Kuiva-aineet"),("Jauheliha",400,"g","Liha/Kana"),("Maito",700,"ml","Maito"),("Kananmuna",3,"kpl","Maito")]),
            ("Kanapasta","Pasta",[("Pasta",400,"g","Kuiva-aineet"),("Kanafilee",400,"g","Liha/Kana"),("Ruokakerma",200,"ml","Maito"),("Sipuli",1,"kpl","Hevi")]),
            ("Jauhelihakastike","Kotiruoka",[("Jauheliha",400,"g","Liha/Kana"),("Peruna",800,"g","Hevi"),("Sipuli",1,"kpl","Hevi"),("Ruokakerma",200,"ml","Maito")]),
            ("Lohikeitto","Kala",[("Lohi",500,"g","Kala"),("Peruna",600,"g","Hevi"),("Porkkana",200,"g","Hevi"),("Ruokakerma",200,"ml","Maito")]),
            ("Tortillat","Texmex",[("Tortilla",8,"kpl","Kuiva-aineet"),("Jauheliha",400,"g","Liha/Kana"),("Tomaatti",300,"g","Hevi"),("Kurkku",1,"kpl","Hevi"),("Juusto",200,"g","Maito")]),
            ("Kanariisi","Kotiruoka",[("Kanafilee",400,"g","Liha/Kana"),("Riisi",300,"g","Kuiva-aineet"),("Porkkana",200,"g","Hevi"),("Sipuli",1,"kpl","Hevi")]),
            ("Kasviskeitto","Kasvis",[("Peruna",500,"g","Hevi"),("Porkkana",400,"g","Hevi"),("Sipuli",2,"kpl","Hevi"),("Ruokakerma",200,"ml","Maito")]),
        ]
        for day, (name, category, ingredients) in enumerate(recipes):
            payload = [dict(product=p, amount=a, unit=u, department=d) for p,a,u,d in ingredients]
            rid = conn.execute("INSERT INTO recipes(name,category,ingredients) VALUES(?,?,?)",
                (name,category,json.dumps(payload,ensure_ascii=False))).lastrowid
            conn.execute("INSERT INTO meal_plan VALUES(?,?,?)",(current_week(),day,rid))
        # Kuvitteelliset testihinnat sentteinä, eivät oikeita tarjouksia.
        products = [
            ("Jauheliha",400,"g",399,379,389),("Kanafilee",400,"g",449,499,429),
            ("Maito",1000,"ml",109,119,99),("Makaroni",400,"g",49,59,55),
            ("Pasta",500,"g",99,119,89),("Peruna",1000,"g",119,99,129),
            ("Porkkana",1000,"g",129,149,119),("Sipuli",1,"kpl",35,29,39),
            ("Ruokakerma",200,"ml",89,99,79),("Kananmuna",10,"kpl",249,279,239),
            ("Lohi",500,"g",899,799,849),("Riisi",1000,"g",199,229,179),
            ("Tortilla",8,"kpl",199,179,189),("Tomaatti",500,"g",199,229,179),
            ("Kurkku",1,"kpl",99,89,109),("Juusto",500,"g",399,429,349)
        ]
        for p,a,u,*prices in products:
            for store, cents in zip(STORES,prices):
                conn.execute("""INSERT INTO offers(store,product,product_key,amount,unit,price_cents,source)
                    VALUES(?,?,?,?,?,?,?)""",(store,p,p.casefold(),a,u,cents,"demo"))
        conn.execute("PRAGMA user_version=1")
