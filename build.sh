#!/usr/bin/env bash
# Render build script
set -o errexit

pip install -r requirements.txt
python manage.py collectstatic --no-input
python manage.py migrate

# Run database seeding during build only when explicitly enabled.
if [ "${SEED_ON_BUILD:-false}" = "true" ]; then
    echo "==> Seeding database..."
    python manage.py seed_exercises
    python manage.py seed_fitlog_data
    python manage.py seed_blueprints
    python manage.py seed_training_splits
fi
