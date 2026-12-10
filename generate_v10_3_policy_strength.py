"""Build a compact dashboard snapshot from the v10.3 SSP1-2.6 Stella database.

Usage:
  python generate_v10_3_policy_strength.py --database <model.isdb> \
      --reference <v10.3_no_policy_annual.csv> --output ssp_v10_3_policy_strength.json

The source .isdb remains local; only the aggregated JSON is used by Streamlit.
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import struct
from datetime import datetime
from pathlib import Path

import numpy as np


INDICATORS = [
    {
        "key": "energy_supply", "name": "Energy_supply", "label": "Energy supply",
        "domain": "Energy", "kind": "flow", "unit": "GWh/year", "scale": 1e6,
        "baseline": "energy.energy_supply",
    },
    {
        "key": "energy_consumption", "name": "Energy_consumption", "label": "Energy consumption",
        "domain": "Energy", "kind": "flow", "unit": "GWh/year", "scale": 1e6,
        "baseline": "energy.energy_consumption",
    },
    {
        "key": "total_crop_market_value", "name": "Total_crop_market_value",
        "label": "Total crop market value", "domain": "Food", "kind": "flow",
        "unit": "billion ZAR/year", "scale": 1e9,
        "baseline": "food_production.total_crop_market_value",
    },
    {
        "key": "local_crop_food_energy", "name": "Local_crop_energy_prod",
        "label": "Calories available from local produce", "domain": "Food", "kind": "flow",
        "unit": "trillion kcal/year", "scale": 1e12,
        "baseline": "food_production.local_crop_energy_prod",
    },
    {
        "key": "total_malaria_incidence", "name": "Total_malaria_incidence",
        "label": "Total malaria incidence", "domain": "Health", "kind": "annual_incidence",
        "unit": "cases/year", "scale": 1.0, "baseline": "malaria.total_malaria_incidence",
    },
]

EXTRA = [
    {"key": "total_allocation_deficit", "name": '"Post-allocation_water_deficit"',
     "label": "Total allocation deficit", "domain": "Water", "kind": "flow",
     "unit": "million m³/year", "scale": 1e6},
    {"key": "coal_energy", "name": "Coal_energy", "label": "Coal energy generation",
     "domain": "Energy", "kind": "flow", "unit": "GWh/year", "scale": 1e6},
    {"key": "renewable_energy_generation", "name": "Renewable_energy_generation",
     "label": "Renewable energy generation", "domain": "Energy", "kind": "flow",
     "unit": "GWh/year", "scale": 1e6},
    {"key": "renewables_fraction", "name": "Renewables_fraction", "label": "Renewable share",
     "domain": "Energy", "kind": "fraction", "unit": "%", "scale": 1.0},
    {"key": "irrigation_water_deficit", "name": "Irrigation_water_deficit_actual",
     "label": "Irrigation water deficit", "domain": "Water", "kind": "flow",
     "unit": "million m³/year", "scale": 1e6},
    {"key": "undernutrition_under_5", "name": "Undernutrition_prevalence_under_5",
     "label": "Undernutrition prevalence under five", "domain": "Health",
     "kind": "fraction", "unit": "%", "scale": 1.0},
    {"key": "schistosomiasis_prevalence", "name": "human_prevalence_proxy",
     "model": "SAC_transmission", "label": "Schistosomiasis prevalence*",
     "domain": "Health", "kind": "fraction", "unit": "%", "scale": 1.0},
]


def get_variable_id(conn: sqlite3.Connection, indicator: dict) -> int:
    rows = conn.execute(
        "SELECT v.id, m.name FROM variables v JOIN models m ON m.id=v.model WHERE v.name=?",
        (indicator["name"],),
    ).fetchall()
    if "model" in indicator:
        rows = [row for row in rows if row[1] == indicator["model"]]
    if len(rows) != 1:
        raise ValueError(f"Expected one variable named {indicator['name']!r}; found {rows}")
    return int(rows[0][0])


def annual_policy(conn: sqlite3.Connection, indicator: dict) -> dict:
    var_id = get_variable_id(conn, indicator)
    runs = conn.execute(
        "SELECT run, numvals, data FROM run_data WHERE variable=? AND tuple=1 "
        "AND constrained=0 ORDER BY run", (var_id,),
    ).fetchall()
    per_year = []
    for run_id, count, blob in runs:
        if count != 420 or len(blob) != count * 8:
            continue
        values = np.asarray(struct.unpack("<" + "d" * count, blob), dtype=float)
        if not np.isfinite(values).all():
            continue
        annual = values.reshape(35, 12)
        if indicator["kind"] in ("flow", "annual_incidence"):
            annual = annual.sum(axis=1)
        else:
            annual = annual.mean(axis=1)
        per_year.append(annual)
    if not per_year:
        raise ValueError(f"No complete trajectories found for {indicator['name']}")
    matrix = np.stack(per_year) / indicator["scale"]
    if indicator["kind"] == "fraction":
        matrix *= 100
    return {
        "p10": np.percentile(matrix, 10, axis=0).tolist(),
        "median": np.percentile(matrix, 50, axis=0).tolist(),
        "p90": np.percentile(matrix, 90, axis=0).tolist(),
        "complete_runs": len(per_year),
    }


def annual_reference(rows: dict[str, dict[str, str]], indicator: dict) -> dict:
    annual_total = indicator["kind"] == "annual_incidence"
    out = {"p10": [], "median": [], "p90": []}
    for year in range(1, 36):
        row = rows[str(year)]
        for stat in ("p10", "median", "p90"):
            col = f"{indicator['baseline']}__{stat}"
            if annual_total and f"{indicator['baseline']}__annual_total_{stat}" in row:
                col = f"{indicator['baseline']}__annual_total_{stat}"
            val = float(row[col]) * 12 / indicator["scale"] if indicator["kind"] == "flow" else float(row[col]) / indicator["scale"]
            if indicator["kind"] == "fraction":
                val *= 100
            out[stat].append(val)
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--reference", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    with args.reference.open(newline="", encoding="utf-8-sig") as f:
        reference_rows = {row["model_year"]: row for row in csv.DictReader(f)}
    with sqlite3.connect(f"file:{args.database}?mode=ro", uri=True) as conn:
        controls = {}
        for name in ("WP1", "WP2", "WP3", "FP1", "FP2", "FP3", "EP1", "EP2"):
            var = conn.execute("SELECT id FROM variables WHERE name=?", (name,)).fetchone()
            if not var:
                continue
            inp = conn.execute("SELECT DISTINCT value FROM constant_inputs WHERE variable=?", (var[0],)).fetchall()
            if not inp:
                blobs = conn.execute("SELECT DISTINCT data FROM run_data WHERE variable=? AND tuple=1 AND numvals=1", (var[0],)).fetchall()
                inp = [(struct.unpack("<d", item[0])[0],) for item in blobs]
            controls[name] = sorted(float(item[0]) for item in inp)

        indicators = {}
        for definition in INDICATORS:
            policy = annual_policy(conn, definition)
            reference = annual_reference(reference_rows, definition)
            clean_def = {k: v for k, v in definition.items() if k not in ("name", "model", "baseline", "scale")}
            indicators[definition["key"]] = {
                **clean_def, "years": list(range(2015, 2050)),
                "reference": reference, "policy": policy,
            }
        extras = {}
        for definition in EXTRA:
            extras[definition["key"]] = {
                **{k: v for k, v in definition.items() if k not in ("name", "scale")},
                "years": list(range(2015, 2050)),
                "policy": annual_policy(conn, definition),
            }

    reference_date = datetime.fromtimestamp(args.reference.stat().st_mtime).strftime("%d %B %Y")
    policy_date = datetime.fromtimestamp(args.database.stat().st_mtime).strftime("%d %B %Y")
    output = {
        "meta": {
            "model": "WEFH SDM v10.3 SSP1-2.6 policy strength",
            "policy_label": "Energy transition (EP1)",
            "policy_description": "Full-strength EP1 transition; all other policy controls are zero.",
            "policy_start_year": 2020,
            "period": "2015–2049",
            "reference_source": args.reference.name,
            "policy_source": args.database.name,
            "reference_note": f"The no-policy reference is an earlier v10.3 SSP1-2.6 snapshot ({reference_date}); the updated EP1 output database is dated {policy_date}. The ensembles were generated separately and are not paired by stochastic seed.",
            "interpretation_note": "Indicative model trajectories for comparison, not forecasts. Bands summarise variation across stored runs; they do not represent all sources of uncertainty.",
            "policy_controls": controls,
            "created_utc": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
        },
        "indicators": indicators,
        "additional_outputs": extras,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {args.output} with {len(indicators)} comparison indicators and {len(extras)} additional outputs")


if __name__ == "__main__":
    main()
