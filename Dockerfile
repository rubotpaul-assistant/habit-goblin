FROM python:3.15-slim-bookworm
WORKDIR /app
COPY pyproject.toml README.md ./
COPY habit_goblin ./habit_goblin
RUN pip install --no-cache-dir . && useradd --system --user-group workshop
COPY gateway.py .
ENV PORT=8080 \
    WORKSHOP_PRODUCT=habit \
    WORKSHOP_COMMAND="python -I -m habit_goblin.workshop" \
    WORKSHOP_READ_TOOLS="habit_list,habit_export_data,habit_get,habits_today,habit_cadence_history,habit_lifecycle_history,habit_events_list,habit_reviews_list,habit_review_get,habit_reminders_list,reminders_due,habit_show_dashboard,habit_show_history"
CMD ["sh", "-ec", "install -d -m 0700 -o workshop -g workshop /data; exec setpriv --reuid=workshop --regid=workshop --clear-groups python -I /app/gateway.py"]
