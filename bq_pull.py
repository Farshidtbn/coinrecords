#!/usr/bin/env python3
"""bq_pull.py v1 - runs the BigQuery jobs for Ethereum history from GitHub Actions (no manual clicks).
Needs: Secret GCP_SA_JSON (service account key, roles: BigQuery Job User + BigQuery Data Editor) and pip package google-cloud-bigquery.
  python3 bq_pull.py events 2024 400   -> builds bt.ev_2024 inside YOUR BigQuery project (one scan of the logs table; cap 400 GB)
  python3 bq_pull.py pools  2024 50    -> data/bq/pools_2024.txt.gz   pair|token0|token1|created|first_liquidity|reserve0|reserve1
  python3 bq_pull.py paths  2024 50    -> data/bq/paths_2024.txt.gz   pair|minute|reserve0|reserve1|syncs   (first 6 h of every listed pool)
  python3 bq_pull.py sql pools 2024    -> only prints the SQL
The last argument is a HARD cap in GB: a job that would bill more is refused by BigQuery itself.
UNTESTED against the real BigQuery (written without access): first run may need a SQL fix, errors are printed."""
import gzip, json, os, sys

TOPIC = {
    "pair": "0x0d3648bd0f6ba80134a33ba9275ac585d9d315f0ad8355cddefde31afa28d0e9",     # V2 PairCreated
    "pool3": "0x783cca1c0412dd0d695e784568c96da2e9c22ff989357a2e8b1d9b2b4e6b7118",    # V3 PoolCreated
    "sync": "0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1",     # V2 Sync
    "swap2": "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",
    "swap3": "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67",
    "init4": "0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438",     # V4 Initialize
    "swap4": "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f",
}
V2F = "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
STABLE6 = ("0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "0xdac17f958d2ee523a2206206994597c13d831ec7")
def hx(e):
    """128-bit hex string -> FLOAT64, written inline (no temp function, so each job is ONE statement)."""
    p = lambda i, w: "CAST(CONCAT('0x', SUBSTR(%s, %d, 8)) AS INT64) * %s" % (e, 1 + 8 * i, w)
    return "(" + " + ".join([p(0, "POW(4294967296, 3)"), p(1, "POW(4294967296, 2)"), p(2, "4294967296"), p(3, "1")]) + ")"


def sql(job, year, proj="PROJECT"):
    y0, y1 = "%d-01-01" % year, "%d-01-01" % (year + 1)
    if job == "events":
        tl = ",".join("'%s'" % TOPIC[k] for k in ("pair", "pool3", "sync", "swap2", "swap3", "init4", "swap4"))
        return ("CREATE OR REPLACE TABLE `%s.bt.ev_%d` AS\n"
                "SELECT block_timestamp AS ts, log_index, address, topics, data\n"
                "FROM `bigquery-public-data.crypto_ethereum.logs`\n"
                "WHERE block_timestamp >= '%s' AND block_timestamp < '%s' AND topics[SAFE_OFFSET(0)] IN (%s)") % (proj, year, y0, y1, tl)
    ev = "`%s.bt.ev_%d`" % (proj, year)
    stab = ",".join("'%s'" % a for a in STABLE6)
    first = """WITH created AS (
  SELECT ts AS t, CONCAT('0x', SUBSTR(topics[SAFE_OFFSET(1)], 27)) AS token0, CONCAT('0x', SUBSTR(topics[SAFE_OFFSET(2)], 27)) AS token1,
         CONCAT('0x', SUBSTR(data, 27, 40)) AS pair
  FROM %s WHERE address = '%s' AND topics[SAFE_OFFSET(0)] = '%s'),
fs AS (
  SELECT c.pair, c.token0, c.token1, c.t AS created,
    ARRAY_AGG(STRUCT(s.ts AS st, s.data AS d) ORDER BY s.ts, s.log_index LIMIT 1)[OFFSET(0)] AS f
  FROM created c JOIN %s s ON s.address = c.pair AND s.topics[SAFE_OFFSET(0)] = '%s'
   AND s.ts BETWEEN c.t AND TIMESTAMP_ADD(c.t, INTERVAL 1 DAY)
  GROUP BY c.pair, c.token0, c.token1, c.t),
cand AS (
  SELECT pair, token0, token1, created, f.st AS first_liq, %s AS r0, %s AS r1 FROM fs)
""" % (ev, V2F, TOPIC["pair"], ev, TOPIC["sync"], hx("SUBSTR(f.d, 35, 32)"), hx("SUBSTR(f.d, 99, 32)"))
    keep = ("(token0 = '%s' AND r0 / 1e18 >= 1.2) OR (token1 = '%s' AND r1 / 1e18 >= 1.2) OR "
            "(token0 IN (%s) AND r0 / 1e6 >= 1500) OR (token1 IN (%s) AND r1 / 1e6 >= 1500)") % (WETH, WETH, stab, stab)
    if job == "pools":
        return first + "SELECT pair, token0, token1, UNIX_SECONDS(created) AS created, UNIX_SECONDS(first_liq) AS first_liq, r0, r1\nFROM cand WHERE " + keep + " ORDER BY created"
    if job == "paths":
        return (first + ", pick AS (SELECT pair, first_liq FROM cand WHERE " + keep + ")\n"
                "SELECT p.pair, UNIX_SECONDS(TIMESTAMP_TRUNC(s.ts, MINUTE)) AS minute,\n"
                "  ARRAY_AGG(" + hx("SUBSTR(s.data, 35, 32)") + " ORDER BY s.ts DESC, s.log_index DESC LIMIT 1)[OFFSET(0)] AS r0,\n"
                "  ARRAY_AGG(" + hx("SUBSTR(s.data, 99, 32)") + " ORDER BY s.ts DESC, s.log_index DESC LIMIT 1)[OFFSET(0)] AS r1, COUNT(*) AS n\n"
                "FROM pick p JOIN %s s ON s.address = p.pair AND s.topics[SAFE_OFFSET(0)] = '%s'\n"
                " AND s.ts BETWEEN p.first_liq AND TIMESTAMP_ADD(p.first_liq, INTERVAL 6 HOUR)\n"
                "GROUP BY p.pair, minute ORDER BY p.pair, minute") % (ev, TOPIC["sync"])
    raise SystemExit("unknown job")


def main():
    a = sys.argv[1:]
    if a and a[0] == "sql":
        print(sql(a[1], int(a[2])))
        return
    job, year, cap = a[0], int(a[1]), float(a[2])
    from google.cloud import bigquery
    info = json.loads(os.environ["GCP_SA_JSON"])
    client = bigquery.Client.from_service_account_info(info, project=info["project_id"])
    cfg = bigquery.QueryJobConfig(maximum_bytes_billed=int(cap * 1e9), use_legacy_sql=False)
    if job == "events":
        client.create_dataset("%s.bt" % info["project_id"], exists_ok=True)
    q = sql(job, year, info["project_id"])
    est = client.query(q, job_config=bigquery.QueryJobConfig(dry_run=True, use_legacy_sql=False)).total_bytes_processed
    print("dry run: this job would process %.1f GB (cap %.0f GB)" % (est / 1e9, cap))
    if est > cap * 1e9:
        raise SystemExit("refused: over the cap")
    res = client.query(q, job_config=cfg).result()
    if job == "events":
        print("table bt.ev_%d built" % year)
        return
    os.makedirs("data/bq", exist_ok=True)
    n = 0
    with gzip.open("data/bq/%s_%d.txt.gz" % (job, year), "wt", encoding="utf-8") as fh:
        for r in res:
            fh.write("|".join(str(x) for x in r.values()) + "\n")
            n += 1
    print("rows written:", n)


if __name__ == "__main__":
    main()
