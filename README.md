# Intelligent Player Analytics and Personalization Platform

This Django project implements a player analytics and personalization platform using the **Steam Game Dataset 2025** as the primary data source.

## Data Source

The project is designed around the normalized Steam 2025 dataset zip:

```text
../data/Steam Game Dataseet 2025.zip
```

Required CSV files inside the zip:

- `applications.csv` - Steam game/application metadata
- `reviews.csv` - user review behaviour and playtime data
- `application_genres.csv` - app-to-genre mapping
- `genres.csv` - genre names
- `application_categories.csv` - app-to-category mapping
- `categories.csv` - category names

The importer links these files with `appid`. In the platform, `author_steamid` is treated as the player identifier and `appid` is treated as the game identifier.

## Scope

Player users can see:

- Their own profile, activity trend, churn risk, and recommendations
- Game catalogue with personal match scores and explanations
- Platform trends based only on aggregated data
- Personalized recommendations based on genre overlap and game popularity

Admin users can see:

- Analytics overview
- Player list and player detail pages
- Churn dashboard
- Model/data evaluation pages
- Django admin backend

## Quick Start

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python manage.py migrate
python manage.py import_steam_2025 --clear --max-reviews 5000 --max-players 100 --max-games 500
python manage.py runserver
```

Demo accounts created by `import_steam_2025`:

- Player: `player_demo` / `demo12345`
- Admin: `admin_demo` / `demo12345`

## Importing More Data

The default command can be scaled up gradually:

```powershell
python manage.py import_steam_2025 --clear --max-reviews 100000 --max-players 1000 --max-games 5000
```

Use `--max-reviews 0` only when you intentionally want to scan all review rows. The full dataset is large, so start with a sample while developing the UI and models.

Useful options:

```text
--dataset-zip                 Path to the Steam 2025 zip file
--max-reviews                 Maximum review rows to scan; 0 means all rows
--max-players                 Maximum player profiles to create
--max-games                   Maximum games to import
--min-reviews-per-player      Prefer players with at least this many reviews
--recommendations-per-player  Recommendation rows per player
--clear                       Delete existing analytics data before import
```

## How The Dataset Is Used

| Project area | Dataset usage |
| --- | --- |
| Player behaviour | `reviews.csv` creates `PlayerGameInteraction` rows |
| Player profile | Reviews are grouped by `author_steamid` |
| Game catalogue | `applications.csv` creates `Game` rows |
| Genre preference | `application_genres.csv + genres.csv` enrich player profiles and recommendations |
| Dashboard trends | Review events are aggregated into `GameTrendSnapshot` |
| Recommendations | Content-based scoring uses preferred genres, Metacritic score, and recommendation totals |
| Churn risk | Proxy risk uses `author_last_played` and `author_playtime_last_two_weeks` |

## Churn Modelling Note

The Steam dataset does not contain confirmed account cancellation or subscription churn events. Therefore, this project treats churn as a **proxy risk indicator** based on recent playtime and last played timestamp, rather than a confirmed churn label.

## Project Structure

```text
config/       Django settings and root URLs
analytics/    Core app for player, game, trend, recommendation, churn, and admin views
templates/    HTML templates
static/       CSS and frontend assets
```

## Privacy Rule

The Player area never exposes other players' raw records. Player trend pages use only aggregated data such as popular games, genre trends, and similar-player group preferences. Individual player lists, detailed churn results, and model evaluation data are restricted to staff/admin users.
