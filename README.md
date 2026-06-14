# Intelligent Player Analytics and Personalization Platform

This is a Django project skeleton for a player analytics platform.

## Scope

Player users can see:

- Their own profile, activity trend, churn risk, and recommendations
- Game catalogue with personal match scores and explanations
- Platform trends based only on aggregated data
- Personalized recommendations

Admin users can see:

- Analytics overview
- Player list and player detail pages
- Churn dashboard
- Model evaluation pages
- Django admin backend

## Quick Start

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_demo_data
python manage.py runserver
```

Demo accounts created by `seed_demo_data`:

- Player: `player_demo` / `demo12345`
- Admin: `admin_demo` / `demo12345`

## Project Structure

```text
config/       Django settings and root URLs
analytics/    Core app for player, game, trend, recommendation, churn, and admin views
templates/    HTML templates
static/       CSS and frontend assets
```

## Privacy Rule

The Player area never exposes other players' raw records. Player trend pages use only aggregated data such as popular games, genre trends, and similar-player group preferences. Individual player lists, detailed churn results, and model evaluation data are restricted to staff/admin users.
