"""Train a credit model, detect drift and sex discrimination, export F1."""

from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path

import numpy as np
import pandas as pd
from catboost import CatBoostClassifier
from evidently import BinaryClassification, DataDefinition, Dataset, Report
from evidently.metrics import FPR, TPR, F1Score, MeanValue, Precision, Recall
from evidently.presets import DataDriftPreset
from prometheus_client import Gauge, start_http_server
from sklearn.datasets import fetch_openml
from sklearn.model_selection import train_test_split

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "monitoring" / "data"
REPORT_DIR = ROOT / "monitoring" / "reports"

POSITIVE_LABEL = "bad"
AGE_SHIFT_YEARS = 5
TARGET_FLIP_SHARE = 0.40
F1_DROP_ALERT = 0.05
FAIRNESS_GAP_ALERT = 0.10
RANDOM_SEED = 42

F1_GAUGE = Gauge(
    "credit_model_f1",
    "F1 of the credit model on the current (drifted) batch",
)
F1_REFERENCE_GAUGE = Gauge(
    "credit_model_f1_reference",
    "F1 of the credit model on the reference batch",
)
F1_DROP_GAUGE = Gauge(
    "credit_model_f1_drop",
    "Reference F1 minus current F1",
)
DRIFT_SHARE_GAUGE = Gauge(
    "credit_dataset_drift_share",
    "Share of columns Evidently marked as drifted",
)
DRIFT_DETECTED_GAUGE = Gauge(
    "credit_data_drift_detected",
    "1 if Evidently found column drift on age or target",
)
FAIRNESS_GAP_GAUGE = Gauge(
    "credit_fairness_f1_gap",
    "Absolute F1 gap between sex groups on the current batch",
)


def load_credit() -> pd.DataFrame:
    """Load OpenML credit-g and derive a binary sex column."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    bunch = fetch_openml(
        "credit-g",
        version=1,
        as_frame=True,
        parser="auto",
        data_home=str(DATA_DIR),
    )
    frame = bunch.frame.copy()
    target_column = bunch.target.name or "class"
    frame = frame.rename(columns={target_column: "target"})
    frame["target"] = frame["target"].astype(str)

    status_column = _find_column(frame.columns, "personal_status", "personal status")
    frame["sex"] = (
        frame[status_column]
        .astype(str)
        .str.lower()
        .map(lambda value: "female" if "female" in value else "male")
    )
    age_column = _find_column(frame.columns, "age")
    if age_column != "age":
        frame = frame.rename(columns={age_column: "age"})
    frame["age"] = pd.to_numeric(frame["age"], errors="coerce")

    for column in list(frame.columns):
        if column in {"target", "sex", "age"}:
            continue
        numeric = pd.to_numeric(frame[column], errors="coerce")
        if numeric.notna().mean() > 0.95:
            frame[column] = numeric
        else:
            frame[column] = frame[column].astype(str)
    return frame


def train_model(
    train: pd.DataFrame,
) -> tuple[CatBoostClassifier, list[str], list[str]]:
    """Fit CatBoost. Sex is held out of the features and used only for fairness."""
    feature_columns = [
        column for column in train.columns if column not in {"target", "sex"}
    ]
    categorical = [
        column
        for column in feature_columns
        if not pd.api.types.is_numeric_dtype(train[column])
    ]
    labels = (train["target"] == POSITIVE_LABEL).astype(int)
    model = CatBoostClassifier(
        iterations=300,
        depth=6,
        learning_rate=0.08,
        loss_function="Logloss",
        auto_class_weights="Balanced",
        random_seed=RANDOM_SEED,
        verbose=False,
        allow_writing_files=False,
    )
    model.fit(train[feature_columns], labels, cat_features=categorical)
    return model, feature_columns, categorical


def attach_predictions(
    frame: pd.DataFrame,
    model: CatBoostClassifier,
    feature_columns: list[str],
) -> pd.DataFrame:
    """Add predicted label and probability of the positive class."""
    scored = frame.copy()
    probabilities = model.predict_proba(scored[feature_columns])[:, 1]
    scored["prediction_proba"] = probabilities
    scored["prediction"] = np.where(probabilities >= 0.5, POSITIVE_LABEL, "good")
    return scored


def simulate_drift(frame: pd.DataFrame, rng: np.random.Generator) -> pd.DataFrame:
    """Shift age by +5 years and increase the share of the bad class."""
    drifted = frame.copy()
    drifted["age"] = drifted["age"].astype(float) + AGE_SHIFT_YEARS
    good_index = drifted.index[drifted["target"].eq("good")].to_numpy()
    n_flip = max(1, int(len(good_index) * TARGET_FLIP_SHARE))
    flip_index = rng.choice(good_index, size=n_flip, replace=False)
    drifted.loc[flip_index, "target"] = POSITIVE_LABEL
    return drifted


def _definition(frame: pd.DataFrame) -> DataDefinition:
    numerical = [
        column
        for column in frame.columns
        if column not in {"target", "prediction"}
        and pd.api.types.is_numeric_dtype(frame[column])
    ]
    categorical = [column for column in frame.columns if column not in set(numerical)]
    return DataDefinition(
        numerical_columns=numerical,
        categorical_columns=categorical,
        classification=[
            BinaryClassification(
                target="target",
                prediction_labels="prediction",
                prediction_probas="prediction_proba",
                pos_label=POSITIVE_LABEL,
            )
        ],
    )


def _dataset(frame: pd.DataFrame) -> Dataset:
    return Dataset.from_pandas(frame, data_definition=_definition(frame))


def run_reports(reference: pd.DataFrame, current: pd.DataFrame) -> dict:
    """Run Evidently drift and per-sex quality reports."""
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    reference_ds = _dataset(reference)
    current_ds = _dataset(current)

    drift_columns = [
        column
        for column in reference.columns
        if column not in {"prediction", "prediction_proba"}
    ]
    drift_report = Report([DataDriftPreset(columns=drift_columns)], include_tests=True)
    drift_snapshot = drift_report.run(current_ds, reference_ds)
    drift_snapshot.save_html(str(REPORT_DIR / "data_drift.html"))

    drift_payload = drift_snapshot.dict()
    reference_f1 = _single_metric(reference_ds, F1Score())
    current_f1 = _single_metric(current_ds, F1Score())
    # GroupBy in Evidently 0.7.23 repeats the full-dataset value for every
    # label, so each sex is scored as its own Evidently dataset.
    fairness_groups = {
        label: _group_quality(reference, label) for label in ("female", "male")
    }
    drifted_columns = [
        test["name"].removeprefix("Value Drift for column ")
        for test in drift_payload["tests"]
        if test["name"].startswith("Value Drift for column ")
        and test["status"] == "FAIL"
    ]
    drift_count = next(
        item["value"]
        for item in drift_payload["metrics"]
        if str(item["config"].get("type", "")).endswith("DriftedColumnsCount")
    )

    def by_sex(metric: str) -> dict[str, float]:
        return {
            "female": fairness_groups["female"][metric],
            "male": fairness_groups["male"][metric],
        }

    f1_by_sex = by_sex("F1Score")
    tpr_by_sex = by_sex("TPR")
    fpr_by_sex = by_sex("FPR")
    precision_by_sex = by_sex("Precision")
    selection_by_sex = by_sex("selection_rate")
    f1_gap = abs(f1_by_sex["female"] - f1_by_sex["male"])
    tpr_gap = abs(tpr_by_sex["female"] - tpr_by_sex["male"])
    fpr_gap = abs(fpr_by_sex["female"] - fpr_by_sex["male"])
    selection_gap = abs(selection_by_sex["female"] - selection_by_sex["male"])

    summary = {
        "dataset": "sklearn.datasets.fetch_openml('credit-g')",
        "model": "CatBoostClassifier",
        "positive_label": POSITIVE_LABEL,
        "reference_rows": int(len(reference)),
        "current_rows": int(len(current)),
        "reference_bad_share": float((reference["target"] == POSITIVE_LABEL).mean()),
        "current_bad_share": float((current["target"] == POSITIVE_LABEL).mean()),
        "age_shift_years": AGE_SHIFT_YEARS,
        "target_flip_share_of_good": TARGET_FLIP_SHARE,
        "f1_reference": reference_f1,
        "f1_current": current_f1,
        "f1_drop": reference_f1 - current_f1,
        "f1_alert_drop": F1_DROP_ALERT,
        "drifted_columns": drifted_columns,
        "drifted_column_count": drift_count["count"],
        "drift_share": drift_count["share"],
        "data_drift_detected": ("age" in drifted_columns)
        and ("target" in drifted_columns),
        "fairness_by_sex": {
            "evaluated_on": "reference holdout with original labels",
            "f1": f1_by_sex,
            "precision": precision_by_sex,
            "tpr": tpr_by_sex,
            "fpr": fpr_by_sex,
            "selection_rate": selection_by_sex,
            "f1_gap": f1_gap,
            "tpr_gap": tpr_gap,
            "fpr_gap": fpr_gap,
            "selection_rate_gap": selection_gap,
            "gap_threshold": FAIRNESS_GAP_ALERT,
            "discrimination_detected": max(f1_gap, tpr_gap, fpr_gap, selection_gap)
            >= FAIRNESS_GAP_ALERT,
        },
        "reports": {
            "data_drift": str(REPORT_DIR / "data_drift.html"),
            "fairness_female": str(REPORT_DIR / "fairness_female.html"),
            "fairness_male": str(REPORT_DIR / "fairness_male.html"),
        },
    }
    (REPORT_DIR / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return summary


def publish_metrics(summary: dict) -> None:
    """Push the latest batch metrics into the Prometheus registry."""
    F1_GAUGE.set(summary["f1_current"])
    F1_REFERENCE_GAUGE.set(summary["f1_reference"])
    F1_DROP_GAUGE.set(summary["f1_drop"])
    DRIFT_SHARE_GAUGE.set(summary["drift_share"])
    DRIFT_DETECTED_GAUGE.set(1 if summary["data_drift_detected"] else 0)
    FAIRNESS_GAP_GAUGE.set(summary["fairness_by_sex"]["f1_gap"])


def run() -> dict:
    """Load data, train, simulate drift, and evaluate with Evidently."""
    rng = np.random.default_rng(RANDOM_SEED)
    frame = load_credit()
    train, holdout = train_test_split(
        frame,
        test_size=0.3,
        random_state=RANDOM_SEED,
        stratify=frame["target"],
    )
    model, feature_columns, _categorical = train_model(train)
    reference = attach_predictions(holdout, model, feature_columns)
    current = simulate_drift(reference, rng)
    current = attach_predictions(current, model, feature_columns)
    return run_reports(reference, current)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Keep a Prometheus metrics endpoint running after the report",
    )
    parser.add_argument("--port", type=int, default=9108)
    args = parser.parse_args(argv)

    summary = run()
    publish_metrics(summary)
    fairness = summary["fairness_by_sex"]
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print(
        "Drift detected:"
        f" {summary['data_drift_detected']} columns={summary['drifted_columns']}"
    )
    print(
        "Fairness F1 by sex:"
        f" female={fairness['f1']['female']:.3f}"
        f" male={fairness['f1']['male']:.3f}"
        f" gap={fairness['f1_gap']:.3f}"
        f" selection_gap={fairness['selection_rate_gap']:.3f}"
        f" discrimination={fairness['discrimination_detected']}"
    )
    print(
        f"F1 reference={summary['f1_reference']:.3f}"
        f" current={summary['f1_current']:.3f}"
        f" drop={summary['f1_drop']:.3f}"
    )
    if not args.serve:
        return

    start_http_server(args.port, addr="0.0.0.0")
    print(f"Prometheus metrics: http://127.0.0.1:{args.port}/metrics", flush=True)
    threading.Event().wait()


def _single_metric(dataset: Dataset, metric: F1Score) -> float:
    payload = Report([metric], include_tests=False).run(dataset).dict()
    return float(payload["metrics"][0]["value"])


def _group_quality(frame: pd.DataFrame, label: str) -> dict[str, float]:
    """Evidently quality metrics for one sex group."""
    part = frame[frame["sex"] == label].copy()
    part["predicted_bad"] = (part["prediction"] == POSITIVE_LABEL).astype(float)
    snapshot = Report(
        [
            F1Score(),
            Precision(),
            Recall(),
            TPR(),
            FPR(),
            MeanValue(column="predicted_bad"),
        ],
        include_tests=False,
    ).run(_dataset(part))
    snapshot.save_html(str(REPORT_DIR / f"fairness_{label}.html"))
    indexed = _index_metrics(snapshot.dict())
    indexed["selection_rate"] = indexed["MeanValue"]
    return indexed


def _find_column(columns: pd.Index, *candidates: str) -> str:
    lowered = {str(column).lower(): str(column) for column in columns}
    for candidate in candidates:
        if candidate.lower() in lowered:
            return lowered[candidate.lower()]
    raise KeyError(f"None of {candidates} found in {list(columns)}")


def _index_metrics(payload: dict) -> dict[str, float]:
    indexed: dict[str, float] = {}
    for item in payload["metrics"]:
        config = item["config"]
        metric_type = str(config.get("type", ""))
        if metric_type.endswith("GroupByMetric"):
            inner = str(config["metric"]["type"]).rsplit(":", maxsplit=1)[-1]
            indexed[f"{inner}:{config['label']}"] = float(item["value"])
            continue
        name = metric_type.rsplit(":", maxsplit=1)[-1]
        if isinstance(item["value"], int | float):
            indexed[name] = float(item["value"])
    return indexed


if __name__ == "__main__":
    main()
