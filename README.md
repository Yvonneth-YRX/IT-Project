# Steam Game Intelligence

A Django decision-support prototype for exploring the Steam catalogue, comparing
game concepts, analysing system-user behaviour, and evaluating explainable game
recommendations.

## Current data architecture

The application deliberately keeps three kinds of evidence separate:

| Evidence | Source | Main tables | Purpose |
| --- | --- | --- | --- |
| Game catalogue | Steam Game Dataset 2025 archive | `Game` | Titles, genres, categories, price, platforms, release date, artwork, Metacritic score, and catalogue popularity |
| Current public reception | Steam Store review endpoint | `SteamReviewSummary`, `SteamReviewSnapshot`, `ImportRun` | Positive/negative recommendation totals, positive percentage, fetch scope, and refresh time |
| System-user behaviour | Registered users or deterministic generated users | `PlayerProfile`, `GameReview`, `PlayerGameInteraction`, `RecommendationDelivery`, `RecommendationEvent` | Player dashboards, audience groups, inactivity monitoring, recommendation evaluation, and interface demonstrations |

The catalogue archive is not used as a source of player histories. The
catalogue importer reads only:

- `applications.csv`
- `application_genres.csv`
- `genres.csv`
- `application_categories.csv`
- `categories.csv`

All current public Steam opinion is synchronised from:

```text
https://store.steampowered.com/appreviews/<appid>?json=1
```

Steam's binary recommendation result is kept as positive/negative counts. It
is not converted into an invented five-star score. Missing evidence is shown
as `N/A`, not `0`.

## User roles

Players can register, maintain a profile and avatar, declare genre interests,
browse the catalogue, open game details, write one editable review per game,
and receive explainable recommendations. Staff users can access the market,
player, inactivity, concept-positioning, data-quality, and model-performance
workspaces. Anonymous visitors can browse the public overview and catalogue.

## Local setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Import or refresh catalogue metadata when the archive changes:

```powershell
python manage.py import_steam_2025 --max-games 0
```

`--dataset-zip` accepts an alternative archive path. `--max-games 0` imports
every valid game; a positive value keeps the most popular rows from the source.
This command updates shared `Game` fields only and never creates players,
reviews, interactions, recommendations, or privileged accounts.

## Steam review synchronisation

Run a bounded incremental refresh:

```powershell
python manage.py sync_steam_reviews --limit 100 --stale-hours 24
```

Or run the combined refresh and quality audit:

```powershell
python manage.py refresh_operational_data --limit 250 --stale-hours 24 --delay-ms 250
```

Games with no cache are selected first, followed by the oldest successful
cache. Page requests read the local cache and therefore do not depend directly
on Steam availability. `--appid` refreshes a selected game, while `--force`
overrides freshness checks for a deliberate manual refresh.

`SteamReviewSummary` stores the latest state. `SteamReviewSnapshot` stores one
aggregate per game and day for change-over-time analysis. `ImportRun` records
each catalogue or Steam synchronisation run, including failures.

## Generated demonstration cohort

The default `ANALYTICS_DATA_MODE=demo` uses a deterministic local cohort for
player analysis and ML demonstrations. Rebuild it with:

```powershell
python manage.py seed_local_analysis --players 480 --games 180 --interactions-per-player 28 --recommendations-per-player 20 --seed 20260819 --clear
```

The generator creates four playtime/satisfaction combinations, varied activity
dates, time-ordered reviews, recommendation deliveries, and recommendation
events. Generated records are labelled `synthetic_local` and
`GameReview.is_synthetic=True`; they remain distinguishable from registered
user activity inside the database even when the demo dashboard includes them.

Set `ANALYTICS_DATA_MODE=observed` to restrict player analysis to registered
local or future Steam-connected accounts. Steam aggregate review counts are
game-level market evidence and are not treated as individual player histories.

Run the data audit after regeneration or imports:

```powershell
python manage.py audit_analysis_quality
```

The audit checks Steam denominators, rating/sentiment mappings, source
separation, interaction links, recommendation event order, timestamps, profile
aggregates, and experiment comparability.

## Machine-learning workflow

Recommendation experiments use a time-aware leave-last-positive-out split and
compare:

- global popularity;
- positive genre overlap;
- Content V2, using recency-weighted genre/category TF-IDF plus release and
  platform compatibility.

The report includes Hit Rate/Recall@K, Precision@K, NDCG@K, MRR, catalogue
coverage, segment diagnostics, and a paired bootstrap confidence interval.
Only interactions before each withheld target are used to construct features.

K-Means is used as an exploratory behavioural grouping method. Activity counts
are log-transformed, features are standardised, and candidate values of K are
compared using silhouette score, inertia, cluster sizes, and Adjusted Rand
Index stability. The audience matrix shown to analysts is separately defined
by playtime and positive-review rate so all four practical combinations remain
visible.

Run the experiments:

```powershell
python manage.py run_ml_experiments --data-mode demo --top-k 5 10 --min-history 5 --cluster-min-k 2 --cluster-max-k 6 --random-seed 42 --bootstrap-resamples 1000 --generate-shadow --shadow-player-limit 480
```

Run stability checks without replacing the stored cohort:

```powershell
python manage.py run_ml_stability --seeds 42,73,101,314,20260819 --player-sizes 320,480 --games 180 --interactions-per-player 28 --top-k 10 --min-history 5 --cluster-min-k 2 --cluster-max-k 6
```

### Future inactivity experiment

For the graduation-project demonstration, the system can derive a future
30-day inactivity label from later dated interactions, then train an
interpretable logistic-regression experiment using only behaviour available at
each earlier snapshot:

```powershell
python manage.py run_inactivity_predictions --data-mode demo --horizon-days 30 --min-history 3
```

The latest snapshot is held out for testing. A sigmoid calibration step is fit
only within the earlier training snapshots, and the stored run reports ROC-AUC,
average precision, calibration loss, precision, recall and F1. Logistic regression
and random forest both use the same fixed 0.50 classification threshold; the
deterministic inactivity rule has no ROC-AUC because it does not emit probabilities.
The interface separates the full held-out risk distribution from the compact list
of the twenty highest-risk profiles. Use `--rebuild-labels` to replace older label
windows for the selected cohort and horizon. These are synthetic
experiment results, not claims about real-player churn. In observed mode, the
same command requires enough real dated interactions and both outcome classes.

Experiment outputs are versioned in `AnalysisRun`. Visible and shadow rankings
are stored in `RecommendationDelivery`; impressions, clicks, detail views,
favourites, and dismissals are stored in `RecommendationEvent`. A model is not
promoted only because offline demo metrics look favourable: the serving policy
also requires adequate observed feedback.

The system does not claim a supervised churn prediction because it has no
verified churn label. Inactivity is a transparent rule based on elapsed time
since `PlayerProfile.last_active_at`.

## Production and verification

Set production environment variables from `.env.example`, including a strong
secret key, allowed hosts, trusted HTTPS origins, database URL, email settings,
and persistent media storage. A typical start sequence is:

```text
python manage.py migrate
python manage.py collectstatic --noinput
gunicorn config.wsgi:application
```

Run the complete pre-release check with:

```powershell
.\scripts\release_check.ps1
```

The `/health/` endpoint verifies database readiness and reports Steam-cache age
as operational metadata. SQLite is appropriate for one-machine development;
use PostgreSQL and persistent avatar storage for a multi-instance deployment.

### Password-reset email

For local development, copy `.env.example` to a private `.env` file and set
the `DJANGO_EMAIL_*` entries for an SMTP account. The project reads that file
at startup, while environment variables supplied by a hosting platform take
precedence. Keep `.env` out of version control.

Use an SMTP password or app password issued by the provider rather than your
normal mailbox password. `DJANGO_DEFAULT_FROM_EMAIL` must use a sender address
that the provider permits. The supplied example is for port 587 with STARTTLS;
for an SSL-only port such as 465, set `DJANGO_EMAIL_USE_TLS=false` and
`DJANGO_EMAIL_USE_SSL=true`. After restarting the server, submit your own
address through `/accounts/password-reset/` and verify both delivery and that
the returned link can set a new password. Do not use the console email backend
when you expect a real message.

## Project structure

```text
config/       Django settings, environment handling, and root routing
analytics/    Models, views, forms, analysis logic, ML, commands, and tests
templates/    Role-specific server-rendered pages
static/       Theme, responsive layout, and frontend behaviour
scripts/      Operational and release-check wrappers
```

Raw player records remain restricted to the owning user or staff. Public and
player-level trend pages use aggregated evidence, while staff-only routes use
Django permission checks.
