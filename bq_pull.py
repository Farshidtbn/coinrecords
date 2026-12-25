#!/usr/bin/env python3
"""bq_pull.py v2 - BigQuery jobs for Ethereum history, run from GitHub Actions (no manual clicks).
Needs: Secret GCP_SA_JSON (service account key; roles BigQuery Job User + BigQuery Data Editor) and pip package google-cloud-bigquery.
  python3 bq_pull.py catalog 0 0       -> data/bq/catalog.txt : datasets/tables/columns of the public blockchain datasets (free, no bytes)
  python3 bq_pull.py pools  2024 400   -> table bt.pools_2024 in YOUR project + data/bq/pools_2024.txt.gz
                                          pair|token0|token1|created|first_liquidity|reserve0|reserve1   (V2 pairs, quote side >= 1.2 WETH or 1500 stable)
  python3 bq_pull.py paths  2024 200   -> table bt.paths_2024 + data/bq/paths_2024.txt.gz
                                          pair|minute|reserve0|reserve1|syncs|pmin|pmax   (last Sync of every minute + its lowest/highest price ratio r1/r0, first 12 h after the first liquidity)
  python3 bq_pull.py sql pools 2024    -> only prints the SQL
A 4th argument "no" (confirm) prints only the size estimate and runs nothing.
The last argument is a HARD cap in GB of data READ (billed) by that job: BigQuery refuses a job that would read more, before running it.
(The free Sandbox allows 1 TiB of reading per month and 10 GB of STORAGE: that is why no big intermediate table is created.)
UNTESTED against the real BigQuery (written without access): the first run may need a SQL fix, errors are printed."""
import gzip, json, os, sys

SYNC = "0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1"      # V2 Sync(uint112,uint112)
PAIR = "0x0d3648bd0f6ba80134a33ba9275ac585d9d315f0ad8355cddefde31afa28d0e9"      # V2 PairCreated
V2F = "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
STABLE = ("0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "0xdac17f958d2ee523a2206206994597c13d831ec7")   # USDC, USDT (6 decimals)
LOGS = "`bigquery-public-data.crypto_ethereum.logs`"


def hx(e):
    """128-bit hex string -> FLOAT64, inline (each job stays ONE statement, so dry-run and the byte cap work)."""
    p = lambda i, w: "CAST(CAST(CONCAT('0x', SUBSTR(%s, %d, 8)) AS INT64) AS FLOAT64) * %s" % (e, 1 + 8 * i, w)
    return "(" + " + ".join([p(0, "POW(4294967296.0, 3)"), p(1, "POW(4294967296.0, 2)"), p(2, "4294967296.0"), p(3, "1.0")]) + ")"


def sql(job, year, proj="PROJECT"):
    y0, y1, y2 = "%d-01-01" % year, "%d-01-01" % (year + 1), "%d-01-02" % (year + 1)
    stab = ",".join("'%s'" % a for a in STABLE)
    if job == "pools":
        keep = ("(token0 = '%s' AND r0 / 1e18 >= 1.2) OR (token1 = '%s' AND r1 / 1e18 >= 1.2) OR "
                "(token0 IN (%s) AND r0 / 1e6 >= 1500) OR (token1 IN (%s) AND r1 / 1e6 >= 1500)") % (WETH, WETH, stab, stab)
        return ("CREATE OR REPLACE TABLE `%s.bt.pools_%d` AS\n"
                "WITH created AS (\n"
                "  SELECT block_timestamp AS t, CONCAT('0x', SUBSTR(topics[SAFE_OFFSET(1)], 27)) AS token0,\n"
                "         CONCAT('0x', SUBSTR(topics[SAFE_OFFSET(2)], 27)) AS token1, CONCAT('0x', SUBSTR(data, 27, 40)) AS pair\n"
                "  FROM %s WHERE block_timestamp >= '%s' AND block_timestamp < '%s' AND address = '%s' AND topics[SAFE_OFFSET(0)] = '%s'),\n"
                "fs AS (\n"
                "  SELECT c.pair, c.token0, c.token1, c.t AS created,\n"
                "    ARRAY_AGG(STRUCT(s.block_timestamp AS st, s.data AS d) ORDER BY s.block_timestamp, s.log_index LIMIT 1)[OFFSET(0)] AS f\n"
                "  FROM created c JOIN %s s ON s.address = c.pair AND s.topics[SAFE_OFFSET(0)] = '%s'\n"
                "   AND s.block_timestamp >= '%s' AND s.block_timestamp < '%s'\n"
                "   AND s.block_timestamp BETWEEN c.t AND TIMESTAMP_ADD(c.t, INTERVAL 1 DAY)\n"
                "  GROUP BY c.pair, c.token0, c.token1, c.t),\n"
                "cand AS (SELECT pair, token0, token1, created, f.st AS first_liq, %s AS r0, %s AS r1 FROM fs)\n"
                "SELECT pair, token0, token1, UNIX_SECONDS(created) AS created, UNIX_SECONDS(first_liq) AS first_liq, r0, r1\n"
                "FROM cand WHERE %s") % (proj, year, LOGS, y0, y1, V2F, PAIR, LOGS, SYNC, y0, y2,
                                          hx("SUBSTR(f.d, 35, 32)"), hx("SUBSTR(f.d, 99, 32)"), keep)
    if job == "paths":
        return ("CREATE OR REPLACE TABLE `%s.bt.paths_%d` AS\n"
                "SELECT p.pair, UNIX_SECONDS(TIMESTAMP_TRUNC(s.block_timestamp, MINUTE)) AS minute,\n"
                "  ARRAY_AGG(%s ORDER BY s.block_timestamp DESC, s.log_index DESC LIMIT 1)[OFFSET(0)] AS r0,\n"
                "  ARRAY_AGG(%s ORDER BY s.block_timestamp DESC, s.log_index DESC LIMIT 1)[OFFSET(0)] AS r1, COUNT(*) AS n,\n"
                "  MIN(%s / NULLIF(%s, 0)) AS pmin, MAX(%s / NULLIF(%s, 0)) AS pmax\n"
                "FROM `%s.bt.pools_%d` p JOIN %s s ON s.address = p.pair AND s.topics[SAFE_OFFSET(0)] = '%s'\n"
                " AND s.block_timestamp >= '%s' AND s.block_timestamp < '%s'\n"
                " AND UNIX_SECONDS(s.block_timestamp) BETWEEN p.first_liq AND p.first_liq + 43200\n"
                "GROUP BY p.pair, minute") % (proj, year, hx("SUBSTR(s.data, 35, 32)"), hx("SUBSTR(s.data, 99, 32)"),
                                              hx("SUBSTR(s.data, 99, 32)"), hx("SUBSTR(s.data, 35, 32)"), hx("SUBSTR(s.data, 99, 32)"), hx("SUBSTR(s.data, 35, 32)"),
                                              proj, year, LOGS, SYNC, y0, y2)
    raise SystemExit("unknown job")


def catalog(client):
    os.makedirs("data/bq", exist_ok=True)
    with open("data/bq/catalog.txt", "w", encoding="utf-8") as fh:
        for ds in client.list_datasets(project="bigquery-public-data"):
            if not any(k in ds.dataset_id for k in ("blockchain", "crypto")):
                continue
            fh.write("DATASET %s\n" % ds.dataset_id)
            try:
                for t in client.list_tables(ds.reference):
                    fh.write("  TABLE %s\n" % t.table_id)
                    if t.table_id in ("logs", "decoded_events", "token_transfers"):
                        cols = client.get_table(t).schema
                        fh.write("    COLUMNS %s\n" % ", ".join("%s:%s" % (c.name, c.field_type) for c in cols))
            except Exception as e:
                fh.write("  (cannot list: %s)\n" % type(e).__name__)
    print("catalog written: data/bq/catalog.txt")


def main():
    a = sys.argv[1:]
    if a and a[0] == "sql":
        print(sql(a[1], int(a[2])))
        return
    word = (a[0].strip().lower().replace(",", " ").split() or [""])[0]       # tolerant: only the first word counts
    job = word if word in ("catalog", "pools", "paths") else None
    if job is None:
        raise SystemExit("job must be exactly one of: catalog, pools, paths  (got: %r)" % a[0])
    year, cap = int("".join(ch for ch in a[1] if ch.isdigit()) or 0), float(a[2] or 0)
    mode = (a[3] if len(a) > 3 else "yes").strip().lower()
    from google.cloud import bigquery
    info = json.loads(os.environ["GCP_SA_JSON"])
    proj = info["project_id"]
    client = bigquery.Client.from_service_account_info(info, project=proj)
    if job == "catalog":
        catalog(client)
        return
    client.create_dataset("%s.bt" % proj, exists_ok=True)
    if cap <= 0:                                           # cap left at 0 by mistake: use a safe default instead of refusing
        cap = 450.0 if job == "pools" else 300.0
        print("cap_gb was 0: using the default cap of %.0f GB" % cap)
    if job == "paths":
        try:
            client.get_table("%s.bt.pools_%d" % (proj, year))
        except Exception:
            raise SystemExit("paths needs the table bt.pools_%d: run job=pools for %d with confirm=yes FIRST" % (year, year))
    q = sql(job, year, proj)
    est = client.query(q, job_config=bigquery.QueryJobConfig(dry_run=True, use_legacy_sql=False)).total_bytes_processed
    print("dry run: this job reads %.1f GB (cap %.0f GB)" % (est / 1e9, cap))
    if mode != "yes":
        print("ESTIMATE ONLY (confirm=no): nothing was run and nothing was billed. To run it set confirm=yes.")
        return
    if est > cap * 1e9:
        raise SystemExit("refused: over the cap")
    client.query(q, job_config=bigquery.QueryJobConfig(maximum_bytes_billed=int(cap * 1e9), use_legacy_sql=False)).result()
    rows = client.list_rows("%s.bt.%s_%d" % (proj, job, year))          # reading the small result table is free
    os.makedirs("data/bq", exist_ok=True)
    n = 0
    with gzip.open("data/bq/%s_%d.txt.gz" % (job, year), "wt", encoding="utf-8") as fh:
        for r in rows:
            fh.write("|".join(str(x) for x in r.values()) + "\n")
            n += 1
    print("rows written:", n)


if __name__ == "__main__":
    main()
