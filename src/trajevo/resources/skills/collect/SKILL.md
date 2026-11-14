---
name: collect
description: Collect the outside material a business scenario needs - policies, references and real data - recording each item's source and license; use when a task needs material from outside. Includes scripts for GitHub, Hugging Face and arXiv.
---

# collect: outside material for the work at hand

First work out what the scenario needs: policies, procedures, domain data, application documents,
record layouts or attachments. Material can inform the tasks you write or become their input; a
task on business tools often needs only data you write yourself, made to look like real business.

## What to look for

Choose by what `assignment.md` asks for; any format will do:

- **Data**: the raw files of public datasets (csv, xlsx, json, parquet…), statistical reports of
  governments and institutions, real API responses;
- **Documents**: real reports, manuals, contract templates, forms (docx, pdf, pptx, md), public
  minutes;
- **Code**: real repositories (better with their history), configuration files, build scripts;
- **Media, logs, scientific data**: as the task needs;
- **References**: standards, papers, the text of terms and rules, for background.

## What not to collect

- LLM or dialogue training sets, synthetic datasets, pages that only summarise an original;
- benchmark tasks themselves (task sets, solutions, leaderboard samples): every submission is
  compared with the original tasks, and a copy is refused;
- data that holds real people's private information.

## Scripts (`scripts/`: standard library only, JSON output, `HTTPS_PROXY` honoured)

`<materials>` below is the run's `shared/materials/` (`assignment.md` gives its full path).

```bash
python scripts/github.py search-repos "csv parser language:python stars:>200" --limit 10 --sort stars
python scripts/github.py tree owner/repo --ref main
python scripts/github.py issues owner/repo --state closed --limit 20
python scripts/github.py file owner/repo path/in/repo.py <materials>/repos/x.py --ref main
python scripts/github.py clone owner/repo <materials>/repos/repo --ref v1.2.0     # shallow, agent config files removed
python scripts/hf.py search "invoice ocr" --limit 10
python scripts/hf.py info owner/dataset                                        # license, gating, files
python scripts/hf.py rows owner/dataset --config default --split train --length 50
python scripts/hf.py download owner/dataset data/train.csv <materials>/ds/train.csv --max-bytes 20000000
python scripts/arxiv.py search "conservative regridding climate" --limit 10
python scripts/arxiv.py text 2610.02826 <materials>/papers/2610.02826.txt
```

`GITHUB_TOKEN` and `HF_TOKEN` raise rate limits and open gated datasets; leave about 3 seconds
between arXiv requests.

## Where it goes: the run's `shared/materials/`

- Files in subdirectories by purpose, kept as they came (do not convert an xlsx to csv and drop the
  original); at most 20 MB a file. Look here before collecting: earlier builders may have it.
- `sources.md` there, one entry per item: the file, what kind it is (data, document, code,
  media or reference), its format, its source (URL with a version or date), its license, and what
  it holds and what tasks it can serve.

## When you must make data up

When a task needs data no source has (records in a simulated system), make it read like real
business, names of files included: plausible organisations and people (never real people's
details), records that agree with each other, sensible amounts and dates, business-like file and
field names. No gibberish, placeholders, lorem ipsum or test-style names like `test1.csv`. List it
in `sources.md` as simulated and say what it was made from.
