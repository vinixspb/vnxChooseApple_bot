#!/usr/bin/env python3
"""
Товары-двойники в таблице: одна позиция двумя строками.

Откуда берутся. Синхронизация ищет строку по `id`. Если он совпал —
обновляет цену, если нет — дописывает новую строку. Схема `id` за время
жизни таблицы менялась (раньше в него входил регион:
`...-BLUE-INTERNATIONAL`, теперь нет), и каждая позиция, пережившая
смену, получила вторую строку. Старая осталась «в наличии» с ценой,
замороженной на день создания: её `id` больше ни с чем не совпадает,
поэтому цену ей никто не обновляет.

В канале это выглядит как две цены на один товар, и дешевле та, что
верная. Покупатель видит нашу невнимательность раньше нас.

Как отличаем живую строку от мёртвой. Берём поля строки и считаем, какой
`id` по ним построил бы сегодняшний парсер. Совпал — эту строку
синхронизация находит и обновляет, она живая. Не совпал — мёртвая.

Удалять ничего не нужно и опасно: строка может быть в фиде Meta.
Двойники помечаются `out of stock` — в канал и в Mini App они не попадут,
а в таблице останутся.

Usage:
  python run_dedup.py                        # предпросмотр
  python run_dedup.py --apply
  python run_dedup.py --explain '17 Pro Max' # сырые строки по названию
"""

import os
import re
import sys
from collections import defaultdict

from dotenv import load_dotenv
load_dotenv()

from handlers.price_watcher import _infer_memory_from_id, _infer_sim_from_id
from services.price_parser import _make_id
from services.sheets_manager import authorize_gspread


def col_letter(index: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


# Доля наличия, выше которой чистка останавливается и требует --force.
_SANITY_SHARE = 0.25


def _norm(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def memory_of(row: dict) -> str:
    """
    Объём памяти строки.

    Столбцы `memory` и `sim` в таблице у большинства строк ПУСТЫЕ: память
    и тип SIM живут только внутри `id`. Если строить ключ по столбцам,
    256GB, 512GB, 1TB и 2TB сливаются в одну позицию, и чистка двойников
    выкашивает весь модельный ряд, оставив одну строку. Поэтому берём их
    оттуда же, откуда берёт публикация в канал.
    """
    own = str(row.get("memory", "")).strip()
    if own and own != "-":
        return own
    return _infer_memory_from_id(str(row.get("id", "")))


def sim_of(row: dict) -> str:
    own = str(row.get("sim", "")).strip()
    if own and own != "-":
        return own
    return _infer_sim_from_id(str(row.get("id", "")))


def product_key(row: dict) -> tuple:
    """
    Что считаем одним и тем же товаром.

    Регион в ключ не входит: он выводится из типа SIM, а не приходит от
    поставщика. Две строки, различающиеся только им, — это одна позиция,
    и как раз их надо свести.
    """
    group = re.sub(r"^apple\s+", "", _norm(row.get("item_group_id")))
    return (group, _norm(memory_of(row)), _norm(sim_of(row)),
            _norm(row.get("color")))


def canonical_id(row: dict) -> str:
    """
    Какой id построил бы по этой строке сегодняшний парсер.

    Память и SIM берём те же, что и для ключа, — из id, а не из пустых
    столбцов. Иначе у живой строки `...-256GB-ESIM-BLUE` «правильным»
    считался бы `...-BLUE`, она не совпадала бы сама с собой, и признак
    «синхронизация её находит» не срабатывал бы ни разу.
    """
    return _make_id(
        str(row.get("item_group_id", "")),
        memory_of(row),
        sim_of(row),
        str(row.get("color", "")),
    )


def liveness(row: dict) -> int:
    """
    Насколько строка «живая» — то есть обновляет ли её синхронизация.

    2 — id совпал с сегодняшней схемой. Такую строку синхронизация находит
        и правит, сомнений нет.
    1 — id не совпал, но заполнена закупочная цена. Её пишет только этот
        бот, старый скрипт на Apps Script такого столбца не знал. Значит
        строку когда-то трогали отсюда — это свежая ветка, просто схема
        id с тех пор поменялась ещё раз.
    0 — ни то, ни другое: строка досталась от старого скрипта.
    """
    if str(row.get("id", "")).strip().upper() == canonical_id(row).upper():
        return 2
    if "".join(c for c in str(row.get("purchase_price", "")) if c.isdigit()):
        return 1
    return 0


def _price(row: dict) -> int:
    digits = "".join(c for c in str(row.get("price", "")) if c.isdigit())
    return int(digits) if digits else 0


def _explain(rows_all: list, needle: str) -> int:
    """Сырые строки по куску названия — чтобы видеть, а не догадываться."""
    needle = needle.casefold()
    # Ищем и по id: память и SIM живут только там, и искать «2tb» или
    # «nanoesim» по названию бесполезно.
    found = [(n, r) for n, r in rows_all
             if needle in f"{r.get('item_group_id','')} {r.get('title','')} "
                          f"{r.get('id','')}".casefold()]

    if not found:
        print(f"Ничего не нашлось по «{needle}».")
        return 0

    print(f"Строк по «{needle}»: {len(found)}\n")
    mark = {2: "живая (id совпал)", 1: "живая (есть закупка)", 0: "мёртвая"}

    for n, r in found:
        same = str(r.get("id", "")).strip().upper() == canonical_id(r).upper()
        print(f"── строка {n} ─ {mark[liveness(r)]}")
        print(f"   id в таблице  {r.get('id','')}")
        if not same:
            print(f"   id по схеме   {canonical_id(r)}")
        print(f"   группа        {r.get('item_group_id','')!r}")
        print(f"   столбцы:  память {r.get('memory','')!r}   SIM {r.get('sim','')!r}")
        print(f"   в работу: память {memory_of(r)!r}   SIM {sim_of(r)!r}   "
              f"цвет {r.get('color','')!r}")
        print(f"   цена {r.get('price','')}   закупка {r.get('purchase_price','') or '—'}"
              f"   наличие {r.get('availability','')}")
        print(f"   ключ товара   {product_key(r)}")
        print()
    return 0


def main() -> int:
    apply = "--apply" in sys.argv

    explain = None
    if "--explain" in sys.argv:
        i = sys.argv.index("--explain")
        if i + 1 >= len(sys.argv):
            print("❌ После --explain нужен кусок названия, например:")
            print("   python run_dedup.py --explain '17 Pro Max'")
            return 1
        explain = sys.argv[i + 1]

    gc = authorize_gspread()
    if not gc:
        print("❌ Нет доступа к Google Sheets — проверь GOOGLE_CREDENTIALS_JSON в .env")
        return 1

    spreadsheet_id = os.getenv("SPREADSHEET_ID")
    if not spreadsheet_id:
        print("❌ SPREADSHEET_ID не задан в .env")
        return 1

    print("🔗 Подключаемся к Google Sheets...")
    ws = gc.open_by_key(spreadsheet_id).worksheet("vnxSHOP")
    all_values = ws.get_all_values()
    if not all_values:
        print("❌ Таблица пустая")
        return 1

    header = all_values[0]
    if "availability" not in header:
        print("❌ Столбец 'availability' не найден в первой строке")
        return 1
    avail_letter = col_letter(header.index("availability"))

    groups = defaultdict(list)   # ключ товара → [(номер строки, row)]
    in_stock = 0
    rows_all = []                # для --explain: вообще всё, включая out of stock

    for n, raw in enumerate(all_values[1:], start=2):
        row = {col: (raw[j] if j < len(raw) else "") for j, col in enumerate(header)}
        if not row.get("id"):
            continue
        rows_all.append((n, row))
        if str(row.get("availability", "")).strip().lower() != "in stock":
            continue
        in_stock += 1
        groups[product_key(row)].append((n, row))

    if explain is not None:
        return _explain(rows_all, explain)

    retire = []     # (номер строки, row) — двойники, которых перекрывает живая
    orphans = []    # дублей нет, но строка мёртвая — цену ей не обновят
    ambiguous = []  # двойники есть, а живой среди них нет

    for key, rows in groups.items():
        best = max(liveness(r) for _, r in rows)

        if len(rows) == 1:
            if best == 0:
                orphans.append(rows[0])
            continue

        if best == 0:
            ambiguous.append((key, rows))
            continue

        # Оставляем одну строку с наибольшим признаком жизни, остальные гасим.
        #
        # При равенстве держим НИЖНЮЮ. Синхронизация строит карту «id → номер
        # строки» прямым проходом сверху вниз, и при одинаковых id в ней
        # остаётся последний. То есть из двух строк с одним id обновляется
        # нижняя, а верхняя заморожена. Погасив нижнюю, мы погасили бы ровно
        # ту, которую бот тут же вернёт в наличие следующим прайсом.
        kept = False
        for n, r in sorted(rows, key=lambda p: (-liveness(p[1]), -p[0])):
            if not kept and liveness(r) == best:
                kept = True
                continue
            retire.append((n, r))

    print(f"   строк «в наличии»: {in_stock}")
    print(f"   различных товаров: {len(groups)}\n")

    if ambiguous:
        print(f"⚠️  Двойники без живой строки: {len(ambiguous)} товаров\n")
        print("   Ни один id не совпадает с сегодняшней схемой — какую строку")
        print("   считать верной, автоматически не решить. Трогать не будем.\n")
        for key, rows in ambiguous[:10]:
            name = rows[0][1].get("item_group_id") or "?"
            print(f"     {name[:40]:<42} строки: "
                  f"{', '.join(str(n) for n, _ in rows)}")
        if len(ambiguous) > 10:
            print(f"     ... и ещё {len(ambiguous) - 10}")
        print()

    if orphans:
        print(f"⚠️  Строки, которым цену уже никто не обновит: {len(orphans)}\n")
        print("   id не совпадает со схемой, но двойника нет — позиция в прайсе")
        print("   одна. Цена у неё замерла; станет верной, когда поставщик")
        print("   пришлёт её заново, и тогда же появится двойник.\n")
        for n, row in orphans[:10]:
            name = row.get("item_group_id") or row.get("title") or "?"
            print(f"     [строка {n:>4}]  {name[:38]:<40} {_price(row)} ₽")
        if len(orphans) > 10:
            print(f"     ... и ещё {len(orphans) - 10}")
        print()

    if not retire:
        print("✅ Двойников с живой строкой не найдено.")
        return 0

    print("=" * 76)
    print(f"  Пометить 'out of stock': {len(retire)} строк")
    print("=" * 76)
    print(f"\n  {'строка':>7}  {'товар':<24}{'память':>7}{'SIM':>13}"
          f"{'цвет':>11}{'гасим':>9}{'остаётся':>10}  почему")

    kept = {}
    for key, rows in groups.items():
        best = max(liveness(r) for _, r in rows)
        for n, r in sorted(rows, key=lambda p: (-liveness(p[1]), -p[0])):
            if liveness(r) == best:
                kept[key] = (_price(r), str(r.get("id", "")).strip().upper())
                break

    why = {2: "id совпал", 1: "есть закупка", 0: "старая схема id"}
    for n, row in sorted(retire):
        key = product_key(row)
        kept_price, kept_id = kept.get(key, (0, ""))
        if str(row.get("id", "")).strip().upper() == kept_id:
            reason = "тот же id, бот правит нижнюю"
        else:
            reason = why[liveness(row)]
        name = (row.get("item_group_id") or "?").replace("Apple ", "")
        print(f"  {n:>7}  {name[:23]:<24}{memory_of(row):>7}{sim_of(row)[:12]:>13}"
              f"{str(row.get('color', ''))[:10]:>11}"
              f"{_price(row):>9}{kept_price:>10}  {reason}")

    if not apply:
        print("\n🔍 Это ПРЕДПРОСМОТР — в таблицу ничего не записано.")
        print("   Записать:  python run_dedup.py --apply")
        return 0

    # Предохранитель. Один раз ключ товара уже оказался слишком грубым —
    # столбцы memory и sim в таблице пустые, и весь модельный ряд слипся
    # в одну позицию. С таким ключом чистка погасила бы почти весь прайс,
    # а предпросмотр на четыреста строк глазами не проверяется.
    share = len(retire) / in_stock if in_stock else 0
    if share > _SANITY_SHARE and "--force" not in sys.argv:
        print(f"\n🛑 Под нож идёт {share:.0%} наличия ({len(retire)} из {in_stock}).")
        print("   Столько двойников сразу не бывает — скорее всего ключ")
        print("   товара склеил разные позиции. Проверь любую пару:")
        print("     python run_dedup.py --explain '<название>'")
        print("   Если всё же так и надо — добавь --force.")
        return 1

    print("\n⏳ Записываем...")
    ws.batch_update(
        [{"range": f"{avail_letter}{n}", "values": [["out of stock"]]}
         for n, _ in retire],
        value_input_option="RAW",
    )
    print(f"✅ Помечено 'out of stock': {len(retire)} строк")
    print("\n   Чтобы прайс в канале обновился:")
    print("   systemctl restart vnx-apple-shop.service")
    print("   touch /opt/vnxChooseApple_bot/data/publish_now.flag")
    return 0


if __name__ == "__main__":
    sys.exit(main())
