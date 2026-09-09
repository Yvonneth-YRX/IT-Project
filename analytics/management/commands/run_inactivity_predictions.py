"""Train a time-aware, explainable inactivity-risk experiment on local behaviour."""

import math
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from sklearn.calibration import CalibratedClassifierCV, calibration_curve
from sklearn.linear_model import LogisticRegression
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, average_precision_score, brier_score_loss, precision_recall_fscore_support, roc_auc_score
from sklearn.metrics import confusion_matrix
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from analytics.data_mode import OBSERVED_USER_SOURCES, include_generated_data
from analytics.models import AnalysisRun, InactivityOutcome, InactivityPrediction, PlayerGameInteraction, PlayerProfile


FEATURE_NAMES = (
    "days_since_last_activity",
    "events_last_7_days",
    "events_last_30_days",
    "review_count_to_date",
    "positive_review_rate",
    "log_playtime_to_date",
    "genre_diversity_to_date",
)
FEATURE_LABELS = {
    "days_since_last_activity": "longer time since the latest activity",
    "events_last_7_days": "recent seven-day activity",
    "events_last_30_days": "recent 30-day activity",
    "review_count_to_date": "more recorded reviews",
    "positive_review_rate": "positive review history",
    "log_playtime_to_date": "higher recorded playtime",
    "genre_diversity_to_date": "broader genre history",
}

# The demonstration compares decision rules on one held-out window. Keeping
# this threshold fixed avoids giving one probabilistic model an advantage by
# tuning its F1 score differently from the others.
COMPARISON_THRESHOLD = 0.50
MODEL_RANDOM_STATE = 42
CALIBRATION_FOLDS = 3
RANDOM_FOREST_PARAMETERS = {
    "n_estimators": 250,
    "min_samples_leaf": 5,
    "class_weight": "balanced",
    "random_state": MODEL_RANDOM_STATE,
}


class Command(BaseCommand):
    """Create historical labels and evaluate a logistic-regression risk model."""

    help = "Create synthetic/observed future-inactivity labels and train an explainable temporal model."

    def add_arguments(self, parser):
        parser.add_argument("--horizon-days", type=int, default=30)
        parser.add_argument("--min-history", type=int, default=3)
        parser.add_argument("--data-mode", choices=["demo", "observed"])
        parser.add_argument("--rebuild-labels", action="store_true")

    def handle(self, *args, **options):
        horizon = options["horizon_days"]
        if horizon < 7 or horizon > 90:
            raise CommandError("--horizon-days must be between 7 and 90.")
        if options["min_history"] < 1:
            raise CommandError("--min-history must be positive.")
        mode = options["data_mode"] or ("demo" if include_generated_data() else "observed")
        sources = (
            (PlayerProfile.DataSource.SYNTHETIC_LOCAL,)
            if mode == "demo"
            else OBSERVED_USER_SOURCES
        )
        profiles = list(PlayerProfile.objects.filter(data_source__in=sources).order_by("id"))
        if not profiles:
            raise CommandError("No profiles are available for the selected data mode.")
        self.histories = defaultdict(list)
        for row in PlayerGameInteraction.objects.filter(player__in=profiles).values(
            "player_id", "occurred_at", "event_type", "playtime_minutes", "is_recommended", "game__genres"
        ):
            self.histories[row["player_id"]].append(row)
        for rows in self.histories.values():
            rows.sort(key=lambda row: row["occurred_at"])
        reference_at = max((rows[-1]["occurred_at"] for rows in self.histories.values() if rows), default=None)
        if reference_at is None:
            raise CommandError("No dated player interactions are available to create labels.")
        snapshots = [reference_at - timedelta(days=days) for days in (horizon * 3, horizon * 2, horizon)]
        outcomes = self.build_outcomes(profiles, snapshots, horizon, mode == "demo", options["rebuild_labels"])
        rows = self.feature_rows(outcomes, options["min_history"])
        if not rows:
            raise CommandError("No labelled snapshots meet the requested history threshold.")
        latest_snapshot = max(row["outcome"].snapshot_at for row in rows)
        train_rows = [row for row in rows if row["outcome"].snapshot_at < latest_snapshot]
        test_rows = [row for row in rows if row["outcome"].snapshot_at == latest_snapshot]
        if len({row["label"] for row in train_rows}) < 2 or len({row["label"] for row in test_rows}) < 2:
            raise CommandError("The time split needs both active and inactive labels in train and test windows.")
        # The base model stays deliberately simple. Calibration is fitted only on
        # the earlier snapshots, so the reported probability is not tuned using
        # the held-out window that appears in the dashboard.
        base_pipeline = Pipeline([
            ("scale", StandardScaler()),
            ("model", LogisticRegression(max_iter=1000, class_weight="balanced", random_state=MODEL_RANDOM_STATE)),
        ])
        pipeline = CalibratedClassifierCV(base_pipeline, method="sigmoid", cv=CALIBRATION_FOLDS)
        pipeline.fit([row["features"] for row in train_rows], [row["label"] for row in train_rows])
        probabilities = pipeline.predict_proba([row["features"] for row in test_rows])[:, 1]
        predictions = (probabilities >= COMPARISON_THRESHOLD).astype(int)
        forest = RandomForestClassifier(**RANDOM_FOREST_PARAMETERS).fit(
            [row["features"] for row in train_rows],
            [row["label"] for row in train_rows],
        )
        forest_probabilities = forest.predict_proba([row["features"] for row in test_rows])[:, 1]
        labels = [row["label"] for row in test_rows]
        rule_predictions = [int(row["features"][0] >= horizon) for row in test_rows]
        precision, recall, f1, _ = precision_recall_fscore_support(
            [row["label"] for row in test_rows], predictions, average="binary", zero_division=0
        )
        metrics = {
            "accuracy": round(float(accuracy_score([row["label"] for row in test_rows], predictions)), 4),
            "precision": round(float(precision), 4), "recall": round(float(recall), 4), "f1": round(float(f1), 4),
            "roc_auc": round(float(roc_auc_score([row["label"] for row in test_rows], probabilities)), 4),
            "average_precision": round(float(average_precision_score([row["label"] for row in test_rows], probabilities)), 4),
            "brier_score": round(float(brier_score_loss([row["label"] for row in test_rows], probabilities)), 4),
            "train_size": len(train_rows), "test_size": len(test_rows),
            "inactive_rate_test": round(sum(row["label"] for row in test_rows) / len(test_rows), 4),
            "decision_threshold": COMPARISON_THRESHOLD,
            "model_comparison": {
                "rule_baseline": self.score(labels, rule_predictions),
                "calibrated_logistic": self.score(labels, predictions, probabilities),
                "random_forest": self.score(
                    labels,
                    forest_probabilities >= COMPARISON_THRESHOLD,
                    forest_probabilities,
                ),
            },
        }
        observed_rate, predicted_rate = calibration_curve(
            [row["label"] for row in test_rows], probabilities, n_bins=5, strategy="quantile"
        )
        metrics["calibration_bins"] = [
            {"observed": round(float(observed), 4), "predicted": round(float(predicted), 4)}
            for observed, predicted in zip(observed_rate, predicted_rate)
        ]
        tn, fp, fn, tp = confusion_matrix(labels, predictions, labels=[0, 1]).ravel()
        metrics["confusion_matrix"] = {"true_negative": int(tn), "false_positive": int(fp), "false_negative": int(fn), "true_positive": int(tp)}
        run = AnalysisRun.objects.create(
            task_type="inactivity_risk_prediction", method_name="logistic_regression", method_version="v1",
            data_version=f"{mode}-future-activity-labels-{reference_at.date().isoformat()}", feature_names=list(FEATURE_NAMES),
            parameters={
                "label": f"no interaction in the {horizon} days after the snapshot",
                "horizon_days": horizon,
                "min_history": options["min_history"],
                "time_split": "earlier snapshots train; latest snapshot test",
                "synthetic_experiment": mode == "demo",
                "comparison_threshold": COMPARISON_THRESHOLD,
                "threshold_policy": "fixed common threshold; no held-out-window tuning",
                "random_state": MODEL_RANDOM_STATE,
                "calibration_folds": CALIBRATION_FOLDS,
                "probability_calibration": "sigmoid calibration fitted inside the earlier-snapshot training data",
                "random_forest_parameters": RANDOM_FOREST_PARAMETERS,
            },
            metrics=metrics, sample_size=len(rows), reference_date=latest_snapshot.date(),
        )
        self.persist_predictions(run, test_rows, probabilities, pipeline)
        self.stdout.write(self.style.SUCCESS(
            f"Inactivity prediction saved: ROC-AUC={metrics['roc_auc']:.3f}, F1={metrics['f1']:.3f}, test={len(test_rows)}."
        ))

    def build_outcomes(self, profiles, snapshots, horizon, is_synthetic, rebuild):
        if rebuild:
            # A deliberate rebuild replaces every prior label window for this
            # cohort and horizon. Without the flag, older windows are retained
            # as provenance while the current windows are refreshed in place.
            InactivityOutcome.objects.filter(
                player__in=profiles,
                horizon_days=horizon,
                is_synthetic=is_synthetic,
            ).delete()
        outcomes = []
        for snapshot in snapshots:
            window_end = snapshot + timedelta(days=horizon)
            for profile in profiles:
                history = self.histories[profile.id]
                if not any(row["occurred_at"] <= snapshot for row in history):
                    continue
                inactive = not any(snapshot < row["occurred_at"] <= window_end for row in history)
                outcome, _ = InactivityOutcome.objects.update_or_create(
                    player=profile, snapshot_at=snapshot, horizon_days=horizon,
                    defaults={"is_inactive": inactive, "is_synthetic": is_synthetic},
                )
                outcomes.append(outcome)
        return outcomes

    def feature_rows(self, outcomes, minimum):
        rows = []
        for outcome in outcomes:
            history = [row for row in self.histories[outcome.player_id] if row["occurred_at"] <= outcome.snapshot_at]
            if len(history) < minimum:
                continue
            latest = history[-1]["occurred_at"]
            reviews = [row for row in history if row["event_type"] == PlayerGameInteraction.EventType.REVIEW]
            decisive = [row for row in reviews if row["is_recommended"] is not None]
            genres = {genre for row in history for genre in (row["game__genres"] or [])}
            features = [
                max(0, (outcome.snapshot_at - latest).days),
                sum(row["occurred_at"] > outcome.snapshot_at - timedelta(days=7) for row in history),
                sum(row["occurred_at"] > outcome.snapshot_at - timedelta(days=30) for row in history),
                len(reviews),
                sum(row["is_recommended"] is True for row in decisive) / len(decisive) if decisive else 0.5,
                math.log1p(sum(row["playtime_minutes"] for row in history)), len(genres),
            ]
            rows.append({"outcome": outcome, "features": features, "label": int(outcome.is_inactive)})
        return rows

    def persist_predictions(self, run, rows, probabilities, pipeline):
        predictions = []
        for row, probability in zip(rows, probabilities):
            risk = "high" if probability >= 0.65 else "medium" if probability >= 0.35 else "low"
            predictions.append(InactivityPrediction(
                player_id=row["outcome"].player_id, analysis_run=run, outcome=row["outcome"],
                probability=Decimal(str(round(float(probability), 4))), risk_level=risk,
                # Keep the UI result-focused. Auditors can still trace the run's
                # feature set and calibration policy through AnalysisRun.
                explanation=[],
            ))
        InactivityPrediction.objects.bulk_create(predictions)

    def score(self, labels, predictions, probabilities=None):
        """Return comparable test-window metrics without tuning on the test set."""
        precision, recall, f1, _ = precision_recall_fscore_support(labels, predictions, average="binary", zero_division=0)
        result = {"accuracy": round(float(accuracy_score(labels, predictions)), 4), "precision": round(float(precision), 4), "recall": round(float(recall), 4), "f1": round(float(f1), 4)}
        if probabilities is not None:
            result["roc_auc"] = round(float(roc_auc_score(labels, probabilities)), 4)
        return result
