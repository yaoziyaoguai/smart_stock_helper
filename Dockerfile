FROM python:3.12-slim

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    GUANSHI_DEFAULT_DB=/data/personal.sqlite3

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && ln -snf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && echo "Asia/Shanghai" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 guanshi \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin guanshi

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=guanshi:guanshi \
    guanshi.py \
    db_backend.py \
    auth_service.py \
    live_http.py \
    live_agent.py \
    live_ledger.py \
    live_model.py \
    live_pools.py \
    live_quant.py \
    live_research.py \
    live_universe.py \
    llm_provider.py \
    local_planner.py \
    screener.py \
    market_feed.py \
    quant_v2.py \
    selection_lab.py \
    quant_auto.py \
    workbench_v2.py \
    action_center.py \
    ai_facts.py \
    alert_channels.py \
    alert_delivery.py \
    quant_open.py \
    scheduler_health.py \
    plan_reminders.py \
    personal_statements.py \
    personal_records.py \
    personal_checks.py \
    personal_book.py \
    periodic_review.py \
    workday_experiment.py \
    briefings.py \
    provider_hithink.py \
    hithink_observation.py \
    hithink_daily.py \
    hithink_dump.py \
    hithink_index.py \
    hithink_store.py \
    hithink_study.py \
    hithink_portfolio.js \
    hithink_portfolio.css \
    hithink_research.js \
    hithink_research.css \
    hithink_view.js \
    hithink_report.html \
    provider_baostock.py \
    research_history.py \
    research_model.py \
    research_strategy.py \
    live_colab.ipynb \
    research_colab.ipynb \
    auth.html \
    auth.css \
    auth.js \
    live.html \
    live.css \
    live.js \
    actions.js \
    personal.js \
    guide.js \
    onboarding.js \
    navigation.js \
    workspace.css \
    selection.js \
    periodic.js \
    index.html \
    app.css \
    app.js \
    challenger.js \
    data.css \
    data.js \
    discover-chart.js \
    lab.css \
    lab.js \
    paper.css \
    paper.js \
    quant.js \
    research.css \
    research.js \
    watch.css \
    watch.js \
    ./
COPY --chown=guanshi:guanshi scripts/migrate_sqlite_to_pg.py ./scripts/migrate_sqlite_to_pg.py

RUN mkdir -p /data && chown 1000:1000 /data

USER guanshi

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/livez', timeout=3)"

ENTRYPOINT ["python", "guanshi.py"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8765", "--after", "20:30"]
