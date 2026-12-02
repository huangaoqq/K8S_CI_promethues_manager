FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY docker-entrypoint.sh /usr/local/bin/ci-dashboard-entrypoint
RUN chmod +x /usr/local/bin/ci-dashboard-entrypoint \
    && python manage.py collectstatic --noinput

EXPOSE 8000

ENTRYPOINT ["ci-dashboard-entrypoint"]
CMD ["gunicorn", "ci_dashboard.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "4", "--timeout", "120", "--access-logfile", "-"]
