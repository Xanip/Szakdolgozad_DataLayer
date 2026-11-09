"""
A hírek automatikus kategorizálásának pontosságvizsgálata kézzel annotált tesztadatkészlet segítségével.

1. Tesztelhető adatcsoportot kell találni amivel a RawNews-t fel lehet tölteni.
2. Ennek az adatcsoportnak a kézzel való kategorizálását el kell végezni, hogy legyen viszonyítási alap.
3. A tesztelhető adatcsoportot fel kell tölteni a RawNews táblába, a ProcessedFlag mező értékét 0-ra állítva.
4. A kategorizáló scriptet futtatni kell a tesztelhető adatcsoporton.
5. Össze kell hasonlítani, hogy melyik ID.s cikkhez melyik kategóriát adta a script, eltért-e a kézzel megadottól.
6. Pontosan eltalált / összes cikk arányát ki kell számolni, és ki kell írni a képernyőre.
7. A tesztelés eredményét és a tesztelt llm modellt el kell menteni egy log fájlba.
8. Törölni kell a tesztelhető adatcsoportot a RawNews táblából és STGnewsCategory táblából, hogy ne zavarja a későbbi feldolgozást.
"""
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path
import openpyxl
import pyodbc
from dotenv import load_dotenv


TESTS_DIR = Path(__file__).resolve().parent
SCRIPT_DIR = TESTS_DIR.parent
PROJECT_ROOT = SCRIPT_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"
DATASET_PATH = TESTS_DIR / "sourceData"/ "NewsAPI_TestDataset3.xlsx"
SCRIPT_PATH = SCRIPT_DIR / "STGnewsCategoriesScript.py"

RAW_COLUMNS = (
	"APIfetchedAt",
	"ProcessedFlag",
	"Title",
	"Description",
	"Url",
	"PublishedAt",
	"Content",
)


def _as_date(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raise ValueError(f"Érvénytelen APIfetchedAt érték: {value!r}")


def _as_datetime(value):
	if isinstance(value, datetime):
		return value
	if isinstance(value, date):
		return datetime.combine(value, time.min)
	raise ValueError(f"Érvénytelen PublishedAt érték: {value!r}")


def _load_test_articles():
	workbook = openpyxl.load_workbook(DATASET_PATH, read_only=True, data_only=True)
	try:
		worksheet = workbook["TestDataset"]
		rows = worksheet.iter_rows(values_only=True)
		headers = next(rows)
		required_headers = set(RAW_COLUMNS) | {"Category"}
		missing_headers = required_headers - set(headers)
		if missing_headers:
			raise ValueError(f"Hiányzó oszlopok a tesztadatban: {sorted(missing_headers)}")

		header_indexes = {header: index for index, header in enumerate(headers)}
		articles = []
		for row in rows:
			if not any(value is not None for value in row):
				continue
			article = {header: row[index] for header, index in header_indexes.items()}
			if not article["Url"] or not article["Category"]:
				raise ValueError("A tesztadat minden sora kötelező Url és Category értéket igényel.")
			articles.append(
				{
					"APIfetchedAt": _as_date(article["APIfetchedAt"]),
					"ProcessedFlag": int(article["ProcessedFlag"] or 0),
					"Title": (article["Title"] or "")[:1000],
					"Description": (article["Description"] or "")[:1000],
					"Url": str(article["Url"])[:2000],
					"PublishedAt": _as_datetime(article["PublishedAt"]),
					"Content": (article["Content"] or "")[:1000],
					"Category": str(article["Category"]).strip(),
				}
			)
		return articles
	finally:
		workbook.close()


def _write_log(payload, log_path):
	log_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def test_categorization_accuracy():
	"""A kézzel kategorizált News API minta pontosságának mérése."""
	load_dotenv(ENV_PATH)
	connection_string = os.getenv("DB_CONNECTION_RAWSTAGING")
	model = os.getenv("OLLAMA_MODEL")
	if not connection_string:
		raise RuntimeError("A DB_CONNECTION_RAWSTAGING nincs beállítva a .env fájlban.")
	if not model:
		raise RuntimeError("Az OLLAMA_MODEL nincs beállítva a .env fájlban.")
	
	safe_model_name = re.sub(r"[^A-Za-z0-9._-]+", "_", model)
	LOG_PATH = TESTS_DIR / "results" / f"categorization_accuracy_log_3_{safe_model_name}.json"

	articles = _load_test_articles()
	if not articles:
		raise ValueError("A tesztadatkészlet üres.")

	connection = pyodbc.connect(connection_string)
	inserted_ids = []
	log_data = {"model": model, "dataset": str(DATASET_PATH), "total_articles": len(articles)}

	try:
		cursor = connection.cursor()

		insert_sql = """
			INSERT INTO RAWnews
				(APIfetchedAt, ProcessedFlag, Title, Description, Url, PublishedAt, Content)
			OUTPUT INSERTED.ArticleID
			VALUES (?, ?, ?, ?, ?, ?, ?)
		"""
		for article in articles:
			cursor.execute(insert_sql, tuple(article[column] for column in RAW_COLUMNS))
			inserted_ids.append(cursor.fetchone()[0])
		connection.commit()
		assert len(inserted_ids) == len(articles), "Nem lett minden tesztadat beszúrva."

		# A kategorizáló script futtatása
		completed = subprocess.run(
			[sys.executable, str(SCRIPT_PATH)],
			cwd=PROJECT_ROOT,
			env=os.environ.copy(),
			capture_output=True,
			text=True,
			check=False,
		)
		if completed.returncode != 0:
			raise RuntimeError(
				"A kategorizáló script hibával állt le.\n"
				f"stdout:\n{completed.stdout}\n"
				f"stderr:\n{completed.stderr}"
			)

		id_placeholders = ", ".join("?" for _ in inserted_ids)
		cursor.execute(
			f"""
				SELECT RAWArticleID, GeneratedCategory
				FROM STGnewsCategory
				WHERE RAWArticleID IN ({id_placeholders})
			""",
			inserted_ids,
		)
		generated = {row.RAWArticleID: row.GeneratedCategory.strip() for row in cursor.fetchall()}
		assert len(generated) == len(articles), "Nem készült staging kategória minden tesztcikkhez."
		expected_by_id = dict(zip(inserted_ids, (article["Category"] for article in articles)))

		category_stats = defaultdict(lambda: {"correct": 0, "total": 0})
		details = []
		for article_id, expected_category in expected_by_id.items():
			generated_category = generated.get(article_id)
			is_correct = generated_category == expected_category
			category_stats[expected_category]["total"] += 1
			category_stats[expected_category]["correct"] += int(is_correct)
			details.append(
				{
					"article_id": article_id,
					"expected_category": expected_category,
					"generated_category": generated_category,
					"correct": is_correct,
				}
			)

		total = len(articles)
		correct = sum(item["correct"] for item in details)
		log_data.update(
			{
				"correct": correct,
				"accuracy": correct / total,
				"category_stats": {
					category: {
						**stats,
						"accuracy": stats["correct"] / stats["total"],
					}
					for category, stats in sorted(category_stats.items())
				},
				"details": details,
			}
		)
		_write_log(log_data, LOG_PATH)

		print(f"Modell: {model}")
		print(f"Összesen: {correct}/{total} ({correct / total:.2%})")
		for category, stats in sorted(category_stats.items()):
			print(f"{category}: {stats['correct']}/{stats['total']} ({stats['correct'] / stats['total']:.2%})")

	except Exception as error:
		log_data["error"] = str(error)
		_write_log(log_data, LOG_PATH)
		raise
	finally:
		cleanup_cursor = connection.cursor()
		if inserted_ids:
			id_placeholders = ", ".join("?" for _ in inserted_ids)
			cleanup_cursor.execute(
				f"DELETE FROM STGnewsCategory WHERE RAWArticleID IN ({id_placeholders})",
				inserted_ids,
			)
			cleanup_cursor.execute(
				f"DELETE FROM RAWnews WHERE ArticleID IN ({id_placeholders})",
				inserted_ids,
			)
		connection.commit()
		cleanup_cursor.close()
		connection.close()

if __name__ == "__main__":
    test_categorization_accuracy()