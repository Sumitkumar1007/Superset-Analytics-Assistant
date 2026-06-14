# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast

import requests
from flask import current_app, request, Response, stream_with_context
from flask_appbuilder.api import expose, protect, safe
from flask_login import current_user
from sqlalchemy import desc, or_

from superset import is_feature_enabled, security_manager
from superset.connectors.sqla.models import SqlaTable
from superset.constants import MODEL_API_RW_METHOD_PERMISSION_MAP
from superset.daos.chart import ChartDAO
from superset.daos.dashboard import DashboardDAO
from superset.daos.dataset import DatasetDAO
from superset.extensions import db, event_logger
from superset.models.dashboard import Dashboard
from superset.models.slice import Slice
from superset.sql.parse import SQLScript
from superset.utils import json
from superset.views.base_api import BaseSupersetApi, requires_json, statsd_metrics

logger = logging.getLogger(__name__)

MAX_CARDS = 8
MAX_CONTEXT_CHARS = 8000
MAX_SQL_ARTIFACT_CHARS = 12000
MAX_CONVERSATION_TURNS = 8
MAX_CONVERSATION_CHARS = 4000
MAX_CONVERSATION_TURN_CHARS = 800
MAX_CHART_DATA_ARTIFACTS = 1
MAX_CHART_DATA_ROWS = 20
SQL_INTENT_RE = re.compile(
    r"\b(sql|query|select|top|bottom|rank|count|sum|avg|average|median|min|max|"
    r"revenue|sales|sold|total|trend|compare|breakdown|distribution|"
    r"where does|show me|list|table|how many|how much|in \d{4}|by year|"
    r"year|quarter|quarterly|quarterwise|month|monthly|monthwise|yearwise)\b",
    re.IGNORECASE,
)
SQL_EXECUTION_RE = re.compile(
    r"\b(run|execute|result|results|answer|show|what|where|which|top|count|"
    r"rank|compare|total|average|sum|revenue|sales|sold|quarter|quarterwise|"
    r"month|monthly|year|yearly|country|countries|state|region|product|"
    r"how many|how much|in \d{4})\b",
    re.IGNORECASE,
)
EXPLICIT_SQL_RE = re.compile(
    r"\b(sql|query|sql lab|write a query|run a query|execute query|"
    r"select\s+)\b",
    re.IGNORECASE,
)
ANALYTICS_INTENT_RE = re.compile(
    r"\b(analyze|breakdown|chart|compare|count|dashboard|dataset|explain|"
    r"filter|metric|query|revenue|sale|sales|show|sql|summarize|table|"
    r"top|total|trend|value|visualization|how many|how much|country|"
    r"countries|growth|population|rural|region|product|products|items|"
    r"order|orders|year|quarter|quarterly|quarterwise|month|monthly|"
    r"monthwise|yearwise|daily|weekly)\b",
    re.IGNORECASE,
)
FOLLOW_UP_INTENT_RE = re.compile(
    r"(\b(it|that|this|those|them|previous|above|same|again|also|and|only|"
    r"top\s+\d+|bottom\s+\d+|\d{4})\b|\bwhat about\b|\bhow about\b|"
    r"\bgive me\b|\bshow me\b|\bcompare with\b|\bcompared to\b|"
    r"\bmonthwise\b|\bquarterwise\b|\byearwise\b|\bdaily\b|\bweekly\b|"
    r"\bbreakdown by\b|\bsplit by\b|^\s*and\b)",
    re.IGNORECASE,
)
OUT_OF_SCOPE_MESSAGE = (
    "I can help answer questions about the dashboards, charts, business metrics, "
    "filters, and data you are viewing. Please ask about the current dashboard "
    "or your business data."
)
GREETING_RE = re.compile(
    r"^\s*(hi|hello|hey|yo|good morning|good afternoon|good evening)\s*[!.?]*\s*$",
    re.IGNORECASE,
)
STOP_WORDS = {
    "about",
    "chart",
    "charts",
    "dashboard",
    "dashboards",
    "dataset",
    "datasets",
    "from",
    "give",
    "help",
    "list",
    "show",
    "superset",
    "table",
    "tables",
    "that",
    "this",
    "what",
    "where",
    "with",
}


@dataclass(frozen=True)
class PageContext:
    href: str
    pathname: str
    search: str
    title: str


class ChatbotRestApi(BaseSupersetApi):
    method_permission_name = {
        **MODEL_API_RW_METHOD_PERMISSION_MAP,
        "message": "read",
        "message_stream": "read",
    }
    allow_browser_login = True
    class_permission_name = "Chatbot"
    resource_name = "chatbot"
    openapi_spec_tag = "Chatbot"

    @expose("/message", methods=("POST",))
    @protect()
    @safe
    @requires_json
    @statsd_metrics
    @event_logger.log_this_with_context(
        action=lambda self, *args, **kwargs: f"{self.__class__.__name__}.message",
        log_to_statsd=True,
    )
    def message(self) -> Response:
        """
        Send a chatbot message.
        ---
        post:
          summary: Send a chatbot message
          responses:
            200:
              description: Chatbot response
            400:
              $ref: '#/components/responses/400'
            401:
              $ref: '#/components/responses/401'
            403:
              $ref: '#/components/responses/403'
        """
        if not is_feature_enabled("CHATBOT"):
            return self.response_404()

        payload = cast(dict[str, Any], request.get_json() or {})
        message = str(payload.get("message", "")).strip()
        page_context = self._parse_page_context(payload.get("page_context"))
        conversation = self._parse_conversation(payload.get("conversation"))
        max_chars = current_app.config["CHATBOT_MAX_MESSAGE_CHARS"]

        if not message:
            return self.response(400, message="Message is required")
        if len(message) > max_chars:
            return self.response(400, message="Message is too long")

        if self._is_greeting(message):
            return self.response(
                200,
                result={
                    "message": (
                        "Hello! I’m here to help you explore this dashboard, "
                        "understand charts, and get insights from your data."
                    ),
                    "configured": True,
                    "context_summary": "",
                    "cards": [],
                    "artifacts": [],
                    "suggestions": [],
                },
            )

        use_analytics_context = self._should_use_analytics_context(
            message,
            conversation,
        )
        if not use_analytics_context:
            return self.response(
                200,
                result={
                    "message": OUT_OF_SCOPE_MESSAGE,
                    "configured": True,
                    "context_summary": "",
                    "cards": [],
                    "artifacts": [],
                    "suggestions": [],
                },
            )

        analytics_message = self._analytics_message(message, conversation)
        context_cards = (
            self._build_context_cards(analytics_message, page_context)
            if use_analytics_context
            else []
        )
        filter_state = (
            self._dashboard_filter_state(page_context)
            if use_analytics_context
            else None
        )
        context_summary = self._context_summary(
            page_context,
            context_cards,
            filter_state,
        )
        api_key = current_app.config.get("CHATBOT_API_KEY")

        try:
            artifacts = self._build_artifacts(
                message=analytics_message,
                page_context=page_context,
                context_summary=context_summary,
                context_cards=context_cards,
                filter_state=filter_state,
                api_key=api_key,
            )
            answer = self._send_to_model(
                message=analytics_message,
                page_context=page_context,
                context_summary=context_summary,
                context_cards=context_cards,
                artifacts=artifacts,
                filter_state=filter_state,
                api_key=api_key,
                conversation=conversation,
            )
        except requests.RequestException as ex:
            logger.warning("Chatbot provider request failed: %s", ex)
            return self.response(502, message="Chatbot provider request failed")

        suggestions = self._llm_suggestions(
            message=analytics_message,
            answer=answer,
            context_summary=context_summary,
            context_cards=context_cards,
            artifacts=artifacts,
            api_key=api_key,
            fallback=self._suggestions(message, context_cards, artifacts),
        )

        return self.response(
            200,
            result={
                "message": answer,
                "configured": True,
                "context_summary": context_summary,
                "cards": context_cards,
                "artifacts": self._response_artifacts(artifacts),
                "suggestions": suggestions,
            },
        )

    @expose("/message/stream", methods=("POST",))
    @protect()
    @requires_json
    @statsd_metrics
    @event_logger.log_this_with_context(
        action=lambda self, *args, **kwargs: (
            f"{self.__class__.__name__}.message_stream"
        ),
        log_to_statsd=True,
    )
    def message_stream(self) -> Response:
        """Stream a chatbot response."""
        if not is_feature_enabled("CHATBOT"):
            return self.response_404()

        payload = cast(dict[str, Any], request.get_json() or {})
        message = str(payload.get("message", "")).strip()
        page_context = self._parse_page_context(payload.get("page_context"))
        conversation = self._parse_conversation(payload.get("conversation"))
        max_chars = current_app.config["CHATBOT_MAX_MESSAGE_CHARS"]

        if not message:
            return self.response(400, message="Message is required")
        if len(message) > max_chars:
            return self.response(400, message="Message is too long")

        if self._is_greeting(message):
            return Response(
                self._stream_static_response(
                    message=(
                        "Hello! I’m here to help you explore this dashboard, "
                        "understand charts, and get insights from your data."
                    ),
                    cards=[],
                    artifacts=[],
                    suggestions=[],
                    context_summary="",
                ),
                mimetype="application/x-ndjson",
            )

        use_analytics_context = self._should_use_analytics_context(
            message,
            conversation,
        )
        if not use_analytics_context:
            return Response(
                self._stream_static_response(
                    message=OUT_OF_SCOPE_MESSAGE,
                    cards=[],
                    artifacts=[],
                    suggestions=[],
                    context_summary="",
                ),
                mimetype="application/x-ndjson",
            )

        analytics_message = self._analytics_message(message, conversation)
        context_cards = (
            self._build_context_cards(analytics_message, page_context)
            if use_analytics_context
            else []
        )
        filter_state = (
            self._dashboard_filter_state(page_context)
            if use_analytics_context
            else None
        )
        context_summary = self._context_summary(
            page_context,
            context_cards,
            filter_state,
        )
        api_key = current_app.config.get("CHATBOT_API_KEY")

        try:
            artifacts = self._build_artifacts(
                message=analytics_message,
                page_context=page_context,
                context_summary=context_summary,
                context_cards=context_cards,
                filter_state=filter_state,
                api_key=api_key,
            )
        except requests.RequestException as ex:
            logger.warning("Chatbot provider request failed: %s", ex)
            return self.response(502, message="Chatbot provider request failed")

        fallback_suggestions = self._suggestions(
            analytics_message, context_cards, artifacts
        )

        return Response(
            stream_with_context(
                self._stream_model_response(
                    message=analytics_message,
                    page_context=page_context,
                    context_summary=context_summary,
                    context_cards=context_cards,
                    artifacts=artifacts,
                    filter_state=filter_state,
                    api_key=api_key,
                    suggestions=fallback_suggestions,
                    conversation=conversation,
                )
            ),
            mimetype="application/x-ndjson",
        )

    def _is_greeting(self, message: str) -> bool:
        return bool(GREETING_RE.match(message))

    def _should_use_analytics_context(
        self,
        message: str,
        conversation: list[dict[str, str]] | None = None,
    ) -> bool:
        if ANALYTICS_INTENT_RE.search(message):
            return True
        return bool(
            conversation
            and self._is_contextual_follow_up(message)
            and self._has_analytics_history(conversation)
        )

    def _analytics_message(
        self,
        message: str,
        conversation: list[dict[str, str]] | None,
    ) -> str:
        if not conversation:
            return message

        previous_request = self._last_analytics_user_message(conversation)
        if not previous_request:
            return message
        if not self._should_resolve_follow_up(message):
            return message

        return (
            "Continue this previous analytics request: "
            f"{previous_request}\n"
            "Apply this follow-up/change and answer only that follow-up: "
            f"{message}"
        )

    def _should_resolve_follow_up(self, message: str) -> bool:
        if self._is_contextual_follow_up(message):
            return True

        terms = self._message_terms(message)
        if len(terms) > 7:
            return False
        has_metric = any(
            term
            in {
                "revenue",
                "sales",
                "sold",
                "total",
                "count",
                "average",
                "avg",
                "growth",
                "population",
            }
            for term in terms
        )
        has_shape_change = any(
            term
            in {
                "monthwise",
                "monthly",
                "quarterwise",
                "quarterly",
                "yearwise",
                "yearly",
                "daily",
                "weekly",
                "breakdown",
                "compare",
            }
            for term in terms
        )
        return has_shape_change and not has_metric

    def _is_contextual_follow_up(self, message: str) -> bool:
        return bool(FOLLOW_UP_INTENT_RE.search(message))

    def _last_analytics_user_message(
        self,
        conversation: list[dict[str, str]],
    ) -> str:
        for item in reversed(conversation[-MAX_CONVERSATION_TURNS:]):
            if item.get("role") != "user":
                continue
            content = item.get("content", "")
            if ANALYTICS_INTENT_RE.search(content):
                return content
        return ""

    def _has_analytics_history(self, conversation: list[dict[str, str]]) -> bool:
        return any(
            item.get("role") == "user"
            and bool(ANALYTICS_INTENT_RE.search(item.get("content", "")))
            for item in conversation[-MAX_CONVERSATION_TURNS:]
        )

    def _parse_page_context(self, raw_context: Any) -> PageContext:
        if isinstance(raw_context, dict):
            return PageContext(
                href=str(raw_context.get("href", "")),
                pathname=str(raw_context.get("pathname", "")),
                search=str(raw_context.get("search", "")),
                title=str(raw_context.get("title", "")),
            )
        return PageContext(
            href="",
            pathname=str(raw_context or ""),
            search="",
            title="",
        )

    def _parse_conversation(self, raw_conversation: Any) -> list[dict[str, str]]:
        if not isinstance(raw_conversation, list):
            return []

        turns: list[dict[str, str]] = []
        for item in raw_conversation[-MAX_CONVERSATION_TURNS:]:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).strip().lower()
            if role not in {"assistant", "user"}:
                continue
            content = str(item.get("content", "")).strip()
            if not content:
                continue
            turns.append(
                {
                    "role": role,
                    "content": content[:MAX_CONVERSATION_TURN_CHARS],
                }
            )
        return turns

    def _dashboard_filter_state(
        self, page_context: PageContext
    ) -> dict[str, Any] | None:
        dashboard_match = re.search(
            r"/superset/dashboard/(?P<identifier>\d+)/?", page_context.pathname
        )
        native_filters_key = self._query_param(
            page_context.search, "native_filters_key"
        )
        if not dashboard_match or not native_filters_key:
            return None

        try:
            from superset.commands.dashboard.filter_state.get import (
                GetFilterStateCommand,
            )
            from superset.commands.temporary_cache.parameters import CommandParameters

            raw_state = GetFilterStateCommand(
                CommandParameters(
                    resource_id=int(dashboard_match.group("identifier")),
                    key=native_filters_key,
                )
            ).run()
            if isinstance(raw_state, str):
                value = json.loads(raw_state)
                return value if isinstance(value, dict) else None
            return raw_state if isinstance(raw_state, dict) else None
        except Exception as ex:  # pylint: disable=broad-exception-caught
            logger.info("Unable to load dashboard filter state: %s", ex)
            return None

    def _filter_state_summary(  # noqa: C901
        self,
        filter_state: dict[str, Any] | None,
    ) -> str:
        if not filter_state:
            return ""

        filters: list[str] = []
        for value in filter_state.values():
            if not isinstance(value, dict):
                continue
            extra_form_data = value.get("extraFormData") or {}
            filter_state_value = value.get("filterState") or {}
            label = filter_state_value.get("label") or filter_state_value.get("value")
            adhoc_filters = extra_form_data.get("adhoc_filters") or []
            native_filters = extra_form_data.get("filters") or []
            time_range = extra_form_data.get("time_range")
            if label:
                filters.append(str(label))
            if time_range:
                filters.append(f"time range: {time_range}")
            for native_filter in native_filters:
                if isinstance(native_filter, dict):
                    column = native_filter.get("col")
                    operator = native_filter.get("op")
                    filter_value = native_filter.get("val")
                    if column and operator:
                        filters.append(f"{column} {operator} {filter_value}")
            for adhoc_filter in adhoc_filters:
                if isinstance(adhoc_filter, dict):
                    subject = adhoc_filter.get("subject")
                    operator = adhoc_filter.get("operator")
                    comparator = adhoc_filter.get("comparator")
                    if subject and operator:
                        filters.append(f"{subject} {operator} {comparator}")
        return "; ".join(filters[:8])

    def _normalized_filter_context(
        self,
        filter_state: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        if not filter_state:
            return []

        filters: list[dict[str, Any]] = []
        for key, value in filter_state.items():
            if not isinstance(value, dict):
                continue
            extra_form_data = value.get("extraFormData") or {}
            filter_state_value = value.get("filterState") or {}
            adhoc_filters = extra_form_data.get("adhoc_filters") or []
            native_filters = extra_form_data.get("filters") or []
            filter_item: dict[str, Any] = {
                "id": str(key),
                "label": filter_state_value.get("label"),
                "value": filter_state_value.get("value"),
                "time_range": extra_form_data.get("time_range"),
                "filters": [],
            }
            if isinstance(native_filters, list):
                filter_item["filters"].extend(
                    {
                        "column": native_filter.get("col"),
                        "operator": native_filter.get("op"),
                        "value": native_filter.get("val"),
                    }
                    for native_filter in native_filters
                    if isinstance(native_filter, dict)
                )
            if isinstance(adhoc_filters, list):
                filter_item["filters"].extend(
                    {
                        "column": adhoc_filter.get("subject"),
                        "operator": adhoc_filter.get("operator"),
                        "value": adhoc_filter.get("comparator"),
                        "expression": adhoc_filter.get("sqlExpression"),
                    }
                    for adhoc_filter in adhoc_filters
                    if isinstance(adhoc_filter, dict)
                )
            filters.append(
                {
                    key: item
                    for key, item in filter_item.items()
                    if item not in (None, "", [])
                }
            )
        return filters[:20]

    def _dashboard_filter_definitions(
        self,
        page_context: PageContext,
    ) -> list[dict[str, Any]]:
        dashboard_match = re.search(
            r"/superset/dashboard/(?P<identifier>[^/?#]+)/?",
            page_context.pathname,
        )
        if not dashboard_match:
            return []

        dashboard = self._get_dashboard(dashboard_match.group("identifier"))
        if not dashboard or not dashboard.json_metadata:
            return []

        try:
            metadata = json.loads(dashboard.json_metadata)
        except json.JSONDecodeError:
            return []

        filter_config = metadata.get("native_filter_configuration")
        if not isinstance(filter_config, list):
            return []

        filters: list[dict[str, Any]] = []
        for item in filter_config:
            if not isinstance(item, dict):
                continue
            targets = item.get("targets") or []
            normalized_targets: list[dict[str, Any]] = []
            if isinstance(targets, list):
                for target in targets:
                    if not isinstance(target, dict):
                        continue
                    column = target.get("column")
                    column_name = (
                        column.get("name")
                        if isinstance(column, dict)
                        else target.get("column")
                    )
                    normalized_targets.append(
                        {
                            key: value
                            for key, value in {
                                "dataset_id": target.get("datasetId"),
                                "column": column_name,
                            }.items()
                            if value not in (None, "")
                        }
                    )
            filters.append(
                {
                    key: value
                    for key, value in {
                        "id": item.get("id"),
                        "name": item.get("name"),
                        "type": item.get("filterType"),
                        "targets": normalized_targets,
                    }.items()
                    if value not in (None, "", [])
                }
            )
        return filters[:30]

    def _dashboard_filter_context(
        self,
        page_context: PageContext,
        filter_state: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "available_filters": self._dashboard_filter_definitions(page_context),
            "active_filters": self._normalized_filter_context(filter_state),
        }

    def _build_context_cards(
        self,
        message: str,
        page_context: PageContext,
    ) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        cards.extend(self._page_cards(page_context))
        cards.extend(self._search_cards(message))
        return self._rank_cards(message, self._dedupe_cards(cards))[:MAX_CARDS]

    def _page_cards(self, page_context: PageContext) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        dashboard_match = re.search(
            r"/superset/dashboard/(?P<identifier>[^/?#]+)/?", page_context.pathname
        )
        if dashboard_match:
            identifier = dashboard_match.group("identifier")
            dashboard = self._get_dashboard(identifier)
            if dashboard:
                cards.append(self._dashboard_card(dashboard, source="current page"))
                cards.extend(
                    self._chart_card(chart, source="current dashboard")
                    for chart in list(dashboard.slices)[:10]
                )

        if chart_id := self._query_param(page_context.search, "slice_id"):
            chart = ChartDAO.find_by_id(chart_id)
            if chart:
                cards.append(self._chart_card(chart, source="current explore chart"))

        return cards

    def _search_cards(self, message: str) -> list[dict[str, Any]]:
        search = self._search_text(message)
        if not search:
            return self._recent_cards()

        like = f"%{search}%"
        dashboard_query = (
            db.session.query(Dashboard)
            .filter(Dashboard.dashboard_title.ilike(like))
            .order_by(desc(Dashboard.changed_on))
            .limit(3)
        )
        chart_query = (
            db.session.query(Slice)
            .filter(
                or_(Slice.slice_name.ilike(like), Slice.datasource_name.ilike(like))
            )
            .order_by(desc(Slice.changed_on))
            .limit(3)
        )
        dataset_query = (
            db.session.query(SqlaTable)
            .filter(or_(SqlaTable.table_name.ilike(like), SqlaTable.schema.ilike(like)))
            .order_by(desc(SqlaTable.changed_on))
            .limit(3)
        )

        cards: list[dict[str, Any]] = []
        cards.extend(
            self._dashboard_card(dashboard, source="search")
            for dashboard in DashboardDAO.query(dashboard_query)
        )
        cards.extend(
            self._chart_card(chart, source="search")
            for chart in ChartDAO.query(chart_query)
        )
        cards.extend(
            self._dataset_card(dataset, source="search")
            for dataset in DatasetDAO.query(dataset_query)
        )
        return cards or self._recent_cards()

    def _recent_cards(self) -> list[dict[str, Any]]:
        dashboard_query = (
            db.session.query(Dashboard).order_by(desc(Dashboard.changed_on)).limit(3)
        )
        chart_query = db.session.query(Slice).order_by(desc(Slice.changed_on)).limit(3)
        dataset_query = (
            db.session.query(SqlaTable).order_by(desc(SqlaTable.changed_on)).limit(2)
        )
        cards: list[dict[str, Any]] = []
        cards.extend(
            self._dashboard_card(dashboard, source="recent")
            for dashboard in DashboardDAO.query(dashboard_query)
        )
        cards.extend(
            self._chart_card(chart, source="recent")
            for chart in ChartDAO.query(chart_query)
        )
        cards.extend(
            self._dataset_card(dataset, source="recent")
            for dataset in DatasetDAO.query(dataset_query)
        )
        return cards

    def _get_dashboard(self, identifier: str) -> Dashboard | None:
        try:
            return DashboardDAO.get_by_id_or_slug(identifier)
        except Exception as ex:  # pylint: disable=broad-exception-caught
            logger.info("Unable to load dashboard context %s: %s", identifier, ex)
            return None

    def _dashboard_card(
        self,
        dashboard: Dashboard,
        source: str,
    ) -> dict[str, Any]:
        charts = list(dashboard.slices)
        return {
            "type": "dashboard",
            "id": dashboard.id,
            "title": dashboard.dashboard_title,
            "subtitle": f"{len(charts)} charts",
            "url": dashboard.url,
            "source": source,
            "metadata": {
                "published": dashboard.published,
                "changed_on": self._safe_datetime(dashboard.changed_on),
                "charts": [chart.slice_name for chart in charts[:8]],
            },
        }

    def _chart_card(self, chart: Slice, source: str) -> dict[str, Any]:
        return {
            "type": "chart",
            "id": chart.id,
            "title": chart.slice_name,
            "subtitle": chart.viz_type,
            "url": chart.url,
            "preview_url": f"/explore/?slice_id={chart.id}&standalone=1&height=260",
            "source": source,
            "metadata": {
                "datasource": chart.datasource_name,
                "changed_on": self._safe_datetime(chart.changed_on),
            },
        }

    def _dataset_card(self, dataset: SqlaTable, source: str) -> dict[str, Any]:
        columns = [
            {"name": column.column_name, "type": column.type}
            for column in list(dataset.columns)[:8]
        ]
        metrics = [metric.metric_name for metric in list(dataset.metrics)[:5]]
        return {
            "type": "dataset",
            "id": dataset.id,
            "title": dataset.table_name,
            "subtitle": dataset.database.database_name
            if dataset.database
            else "Dataset",
            "url": dataset.explore_url,
            "source": source,
            "metadata": {
                "schema": dataset.schema,
                "columns": columns,
                "metrics": metrics,
                "changed_on": self._safe_datetime(dataset.changed_on),
            },
        }

    def _search_text(self, message: str) -> str:
        words = [
            word.lower()
            for word in re.findall(r"[A-Za-z0-9_]{3,}", message)
            if word.lower() not in STOP_WORDS
        ]
        return " ".join(words[:3]).strip()

    def _query_param(self, search: str, key: str) -> str | None:
        pattern = rf"(?:^|[?&]){re.escape(key)}=([^&]+)"
        if match := re.search(pattern, search):
            return match.group(1)
        return None

    def _dedupe_cards(self, cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[tuple[str, int | str]] = set()
        unique: list[dict[str, Any]] = []
        for card in cards:
            key = (str(card.get("type")), cast(int | str, card.get("id", "")))
            if key in seen:
                continue
            seen.add(key)
            unique.append(card)
        return unique

    def _rank_cards(
        self,
        message: str,
        cards: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        terms = self._message_terms(message)

        def score(card: dict[str, Any]) -> tuple[int, int]:
            haystack = " ".join(
                [
                    str(card.get("title") or ""),
                    str(card.get("subtitle") or ""),
                    str(card.get("source") or ""),
                    json.dumps(card.get("metadata") or {}, default=str),
                ]
            ).lower()
            relevance = sum(1 for term in terms if term in haystack)
            source_bonus = 2 if str(card.get("source", "")).startswith("current") else 0
            type_bonus = 1 if card.get("type") == "chart" else 0
            return (relevance + source_bonus + type_bonus, source_bonus)

        return sorted(cards, key=score, reverse=True)

    def _message_terms(self, message: str) -> list[str]:
        return [
            word.lower()
            for word in re.findall(r"[A-Za-z0-9_]{3,}", message)
            if word.lower() not in STOP_WORDS
        ]

    def _context_summary(
        self,
        page_context: PageContext,
        cards: list[dict[str, Any]],
        filter_state: dict[str, Any] | None = None,
    ) -> str:
        page = page_context.title or page_context.pathname or "Superset"
        counts: dict[str, int] = {}
        for card in cards:
            card_type = str(card.get("type"))
            counts[card_type] = counts.get(card_type, 0) + 1
        count_text = ", ".join(f"{count} {kind}" for kind, count in counts.items())
        if filter_text := self._filter_state_summary(filter_state):
            return (
                f"Page: {page}. Context found: {count_text or 'none'}. "
                f"Active filters: {filter_text}."
            )
        return f"Page: {page}. Context found: {count_text or 'none'}."

    def _suggestions(
        self,
        message: str,
        cards: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
    ) -> list[str]:
        artifact = artifacts[0] if artifacts else {}
        chart = next((card for card in cards if card.get("type") == "chart"), None)
        dataset = next((card for card in cards if card.get("type") == "dataset"), None)
        dashboard = next(
            (card for card in cards if card.get("type") == "dashboard"), None
        )

        title = str(
            artifact.get("title")
            or (chart or {}).get("title")
            or (dataset or {}).get("title")
            or (dashboard or {}).get("title")
            or "this data"
        )
        columns = self._artifact_column_names(artifact)
        dimensions = [
            column for column in columns if not self._looks_numeric_column(column)
        ]
        metrics = [column for column in columns if self._looks_numeric_column(column)]
        dimension = (
            self._humanize_identifier(dimensions[0]) if dimensions else "segment"
        )
        metric = (
            self._humanize_identifier(metrics[0])
            if metrics
            else self._metric_from_message(message)
        )

        if artifact:
            suggestions = [
                f"Show the top 5 {dimension} by {metric} in {title}",
                f"Which {dimension} values are outliers in {title}?",
                f"Compare {metric} across {dimension} for {title}",
                f"What trend should I notice in {title}?",
            ]
        elif chart:
            suggestions = [
                f"Explain the main insight in {title}",
                f"What are the highest and lowest values in {title}?",
                f"Which filters would change {title} the most?",
                f"How should I interpret {title}?",
            ]
        elif dataset:
            suggestions = [
                f"What useful metrics can I create from {title}?",
                f"Which columns in {title} are good dimensions?",
                f"Show a sample SQL query for {title}",
                f"What charts should I build from {title}?",
            ]
        elif dashboard:
            suggestions = [
                f"Summarize the key business insights in {title}",
                f"Which chart in {title} should I inspect first?",
                f"What anomalies are visible in {title}?",
                f"What follow-up analysis should I run for {title}?",
            ]
        else:
            suggestions = [
                "Summarize this dashboard",
                "Which chart should I inspect first?",
                "What anomalies are visible in this dashboard?",
                "What follow-up analysis should I run?",
            ]

        return self._dedupe_suggestions(suggestions)[:4]

    def _artifact_column_names(self, artifact: dict[str, Any]) -> list[str]:
        columns = artifact.get("columns")
        if isinstance(columns, list):
            return [
                str(column.get("name", ""))
                for column in columns
                if isinstance(column, dict) and column.get("name")
            ]
        rows = artifact.get("rows")
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return [str(column) for column in rows[0]]
        return []

    def _looks_numeric_column(self, column: str) -> bool:
        normalized = column.lower()
        return bool(
            re.search(
                r"(count|sum|total|avg|average|median|min|max|rate|ratio|pct|"
                r"percent|revenue|sales|sold|quantity|amount|value|population|"
                r"gdp|items|products|deals|price|cost|profit|margin|#)",
                normalized,
            )
        )

    def _metric_from_message(self, message: str) -> str:
        terms = self._message_terms(message)
        return self._humanize_identifier(terms[0]) if terms else "the metric"

    def _humanize_identifier(self, value: str) -> str:
        normalized = value.strip().strip('"')
        normalized = re.sub(
            r"^#\s*of\s+", "number of ", normalized, flags=re.IGNORECASE
        )
        normalized = normalized.replace("_", " ")
        normalized = re.sub(r"\s+", " ", normalized).strip()
        return normalized or "value"

    def _dedupe_suggestions(self, suggestions: list[str]) -> list[str]:
        seen: set[str] = set()
        unique: list[str] = []
        for suggestion in suggestions:
            key = suggestion.lower()
            if key in seen:
                continue
            seen.add(key)
            unique.append(suggestion)
        return unique

    def _send_to_model(
        self,
        message: str,
        page_context: PageContext,
        context_summary: str,
        context_cards: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
        filter_state: dict[str, Any] | None,
        api_key: str | None,
        conversation: list[dict[str, str]],
    ) -> str:
        base_url = current_app.config["CHATBOT_API_BASE_URL"].rstrip("/")
        timeout = current_app.config["CHATBOT_REQUEST_TIMEOUT"]
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        response = requests.post(
            self._chat_completions_url(base_url),
            headers=headers,
            json=self._model_request_payload(
                message=message,
                page_context=page_context,
                context_summary=context_summary,
                context_cards=context_cards,
                artifacts=artifacts,
                filter_state=filter_state,
                conversation=conversation,
            ),
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        message_payload = data["choices"][0]["message"]
        content = (
            message_payload.get("content")
            or message_payload.get("reasoning_content")
            or message_payload.get("reasoning")
            or ""
        )
        return self._clean_model_content(str(content))

    def _stream_static_response(
        self,
        message: str,
        cards: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
        suggestions: list[str],
        context_summary: str,
    ) -> Any:
        yield self._stream_event("delta", text=message)
        yield self._stream_event(
            "done",
            cards=cards,
            artifacts=artifacts,
            suggestions=suggestions,
            context_summary=context_summary,
        )

    def _stream_model_response(
        self,
        message: str,
        page_context: PageContext,
        context_summary: str,
        context_cards: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
        filter_state: dict[str, Any] | None,
        api_key: str | None,
        suggestions: list[str],
        conversation: list[dict[str, str]],
    ) -> Any:
        try:
            answer_chunks: list[str] = []
            yield from self._send_to_model_stream(
                message=message,
                page_context=page_context,
                context_summary=context_summary,
                context_cards=context_cards,
                artifacts=artifacts,
                filter_state=filter_state,
                api_key=api_key,
                conversation=conversation,
                answer_chunks=answer_chunks,
            )
            llm_suggestions = self._llm_suggestions(
                message=message,
                answer="".join(answer_chunks),
                context_summary=context_summary,
                context_cards=context_cards,
                artifacts=artifacts,
                api_key=api_key,
                fallback=suggestions,
            )
            yield self._stream_event(
                "done",
                cards=context_cards,
                artifacts=self._response_artifacts(artifacts),
                suggestions=llm_suggestions,
                context_summary=context_summary,
            )
        except requests.RequestException as ex:
            logger.warning("Chatbot provider stream failed: %s", ex)
            yield self._stream_event(
                "error",
                message="Chatbot provider request failed",
            )

    def _send_to_model_stream(
        self,
        message: str,
        page_context: PageContext,
        context_summary: str,
        context_cards: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
        filter_state: dict[str, Any] | None,
        api_key: str | None,
        conversation: list[dict[str, str]],
        answer_chunks: list[str],
    ) -> Any:
        base_url = current_app.config["CHATBOT_API_BASE_URL"].rstrip("/")
        payload = self._model_request_payload(
            message=message,
            page_context=page_context,
            context_summary=context_summary,
            context_cards=context_cards,
            artifacts=artifacts,
            filter_state=filter_state,
            conversation=conversation,
            stream=True,
        )
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        with requests.post(
            self._chat_completions_url(base_url),
            headers=headers,
            json=payload,
            stream=True,
            timeout=current_app.config["CHATBOT_REQUEST_TIMEOUT"],
        ) as response:
            response.raise_for_status()
            for raw_line in response.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                line = raw_line.strip()
                if line.startswith("data:"):
                    line = line.removeprefix("data:").strip()
                if line == "[DONE]":
                    break
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue
                delta = chunk.get("choices", [{}])[0].get("delta", {})
                content = (
                    delta.get("content")
                    or delta.get("reasoning_content")
                    or delta.get("reasoning")
                    or ""
                )
                cleaned_content = self._clean_model_content(str(content), strip=False)
                if cleaned_content:
                    answer_chunks.append(cleaned_content)
                    yield self._stream_event("delta", text=cleaned_content)

    def _llm_suggestions(
        self,
        message: str,
        answer: str,
        context_summary: str,
        context_cards: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
        api_key: str | None,
        fallback: list[str],
    ) -> list[str]:
        base_url = current_app.config["CHATBOT_API_BASE_URL"].rstrip("/")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        context_json = json.dumps(
            self._business_context_cards(context_cards),
            default=str,
        )[:MAX_CONTEXT_CHARS]
        artifact_json = json.dumps(
            self._business_artifacts(artifacts),
            default=str,
        )[:MAX_SQL_ARTIFACT_CHARS]
        prompt = (
            "Create exactly 4 concise follow-up questions for a business user. "
            "They must be directly related to the latest Superset analytics answer, "
            "the current dashboard, visible chart context, and available "
            "business data. "
            "Write them in plain business language. Do not ask about unrelated "
            "people, politics, news, or general topics. Do not mention internal IDs, "
            "SQL, table names, schema names, column identifiers, or dataset names. "
            "Return only a JSON array of strings.\n\n"
            f"Latest user request: {message}\n"
            f"Assistant answer: {answer[:3000]}\n"
            f"Context summary: {context_summary}\n"
            f"Context cards JSON: {context_json}\n"
            f"Artifacts JSON: {artifact_json}"
        )
        payload = {
            "model": current_app.config["CHATBOT_MODEL"],
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You generate scoped BI analytics follow-up questions as JSON. "
                        "Return valid JSON only."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "max_tokens": 320,
            "temperature": 0.4,
            "stream": False,
        }

        try:
            response = requests.post(
                self._chat_completions_url(base_url),
                headers=headers,
                json=payload,
                timeout=current_app.config["CHATBOT_REQUEST_TIMEOUT"],
            )
            response.raise_for_status()
            data = response.json()
            content = str(data["choices"][0]["message"].get("content") or "")
            suggestions = self._parse_suggestion_list(content)
        except (
            KeyError,
            TypeError,
            json.JSONDecodeError,
            requests.RequestException,
        ) as ex:
            logger.info("Chatbot follow-up generation failed: %s", ex)
            return fallback

        return suggestions or fallback

    def _parse_suggestion_list(self, content: str) -> list[str]:
        text = self._clean_model_content(content)
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r"\[.*\]", text, re.DOTALL)
            value = json.loads(match.group(0)) if match else []
        if not isinstance(value, list):
            return []
        suggestions = [str(item).strip() for item in value if str(item).strip()]
        return self._dedupe_suggestions(suggestions)[:4]

    def _stream_event(self, event_type: str, **payload: Any) -> str:
        return json.dumps({"type": event_type, **payload}, default=str) + "\n"

    def _business_context_cards(
        self,
        context_cards: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        business_cards: list[dict[str, Any]] = []
        for card in context_cards[:MAX_CARDS]:
            raw_metadata = card.get("metadata")
            metadata = (
                cast(dict[str, Any], raw_metadata)
                if isinstance(raw_metadata, dict)
                else {}
            )
            visible_metadata: dict[str, Any] = {}
            if card.get("type") == "dashboard":
                visible_metadata["charts"] = metadata.get("charts", [])
            business_cards.append(
                {
                    "type": card.get("type"),
                    "title": card.get("title"),
                    "subtitle": card.get("subtitle"),
                    "source": card.get("source"),
                    "metadata": visible_metadata,
                }
            )
        return business_cards

    def _business_artifacts(
        self, artifacts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        business_artifacts: list[dict[str, Any]] = []
        for artifact in artifacts:
            business_artifacts.append(
                {
                    "title": artifact.get("title"),
                    "columns": artifact.get("columns"),
                    "rows": artifact.get("rows"),
                    "row_count": artifact.get("row_count"),
                }
            )
        return business_artifacts

    def _response_artifacts(
        self,
        artifacts: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        clean_artifacts: list[dict[str, Any]] = []
        for artifact in artifacts:
            clean_artifact = dict(artifact)
            clean_artifact.pop("relevance", None)
            clean_artifacts.append(clean_artifact)
        return clean_artifacts

    def _model_request_payload(
        self,
        message: str,
        page_context: PageContext,
        context_summary: str,
        context_cards: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
        filter_state: dict[str, Any] | None,
        conversation: list[dict[str, str]],
        stream: bool = False,
    ) -> dict[str, Any]:
        username = getattr(current_user, "username", "unknown")
        context_json = json.dumps(
            self._business_context_cards(context_cards),
            default=str,
        )[:MAX_CONTEXT_CHARS]
        artifact_json = json.dumps(
            self._business_artifacts(artifacts),
            default=str,
        )[:MAX_SQL_ARTIFACT_CHARS]
        filters_json = json.dumps(
            self._dashboard_filter_context(page_context, filter_state),
            default=str,
        )[:MAX_CONTEXT_CHARS]
        conversation_json = json.dumps(conversation, default=str)[
            :MAX_CONVERSATION_CHARS
        ]
        system_prompt = self._system_prompt()
        user_content = (
            f"Superset user: {username}\n"
            f"Current page: {page_context.pathname}\n"
            f"Browser title: {page_context.title}\n"
            f"Context summary: {context_summary}\n"
            f"Context cards JSON: {context_json}\n"
            f"Business result evidence JSON: {artifact_json}\n"
            f"Dashboard filters JSON: {filters_json}\n"
            f"Recent conversation JSON: {conversation_json}\n\n"
            f"Latest user request: {message}"
        )
        return {
            "model": current_app.config["CHATBOT_MODEL"],
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "max_tokens": current_app.config["CHATBOT_MAX_RESPONSE_TOKENS"],
            "temperature": current_app.config["CHATBOT_TEMPERATURE"],
            "stream": stream,
        }

    def _system_prompt(self) -> str:
        return (
            "You are a business-facing analytics assistant inside Apache Superset. "
            "Answer like you are speaking to a business user, not an engineer. "
            "Ground answers in the supplied dashboard, chart, and result context, "
            "but do not expose implementation details. Do not mention internal IDs, "
            "database names, schema names, table names, column identifiers, SQL, "
            "queries, artifacts, payloads, JSON, viz types, or technical "
            "errors unless "
            "the user explicitly asks for technical details. Translate field "
            "names into "
            "plain business language. Refuse unrelated requests outside dashboards, "
            "business metrics, filters, charts, and the data being viewed. If context "
            "is missing, ask for the dashboard, chart, or business metric. Use "
            "supplied "
            "result rows silently as evidence. Use recent conversation only to resolve "
            "follow-up references like it, that chart, previous result, or "
            "same metric. "
            "The latest user request has priority. When data directly answers the "
            "question, state the answer first and cite the visible chart name "
            "when useful. "
            "Do not invent breakdown rows. If the evidence contains only one combined "
            "aggregate value, say it is combined and do not present it as separate "
            "values for multiple categories. "
            "Do not claim that you changed a dashboard or created a chart. "
            "Format answers "
            "with short markdown sections, bullets, and GitHub-flavored markdown pipe "
            "tables for row data. For percentages, show one or two decimal places and "
            "include the percent sign. For changes between percentages, say percentage "
            "points, abbreviated pp only after first use. For multi-year or "
            "multi-segment "
            "values, prefer a compact table instead of long arrow chains in bullets. "
            "Do not imitate tables with spaces, tabs, or plain aligned text. If "
            "the user "
            "is greeting you or making small talk, respond "
            "briefly and do not discuss charts. Prefer concrete business next steps."
        )

    def _build_artifacts(  # noqa: C901
        self,
        message: str,
        page_context: PageContext,
        context_summary: str,
        context_cards: list[dict[str, Any]],
        filter_state: dict[str, Any] | None,
        api_key: str | None,
    ) -> list[dict[str, Any]]:
        if not self._should_use_analytics_context(message):
            return []

        chart_artifacts = self._build_chart_data_artifacts(
            message, context_cards, filter_state
        )
        if (
            chart_artifacts
            and not self._explicit_sql_requested(message)
            and self._chart_artifacts_answer_request(message, chart_artifacts)
        ):
            return chart_artifacts

        if not self._looks_like_sql_request(message, context_cards):
            return chart_artifacts

        dataset = self._best_dataset(context_cards)
        if not dataset or not dataset.database:
            return []

        try:
            security_manager.raise_for_access(datasource=dataset)
            security_manager.raise_for_access(database=dataset.database)
        except Exception as ex:  # pylint: disable=broad-exception-caught
            logger.info("Chatbot SQL context denied for dataset %s: %s", dataset.id, ex)
            return []

        sql_artifact = self._generate_sql_artifact(
            message=message,
            page_context=page_context,
            context_summary=context_summary,
            dataset=dataset,
            filter_state=filter_state,
            api_key=api_key,
        )
        if not sql_artifact.get("sql"):
            return []

        if current_app.config[
            "CHATBOT_ENABLE_SQL_EXECUTION"
        ] and SQL_EXECUTION_RE.search(message):
            self._execute_sql_artifact(sql_artifact, dataset)
            if self._sql_artifact_failed(sql_artifact):
                repaired_artifact = self._repair_sql_artifact(
                    artifact=sql_artifact,
                    message=message,
                    page_context=page_context,
                    context_summary=context_summary,
                    dataset=dataset,
                    filter_state=filter_state,
                    api_key=api_key,
                )
                if repaired_artifact.get("sql"):
                    self._execute_sql_artifact(repaired_artifact, dataset)
                    if not self._sql_artifact_failed(repaired_artifact):
                        sql_artifact = repaired_artifact
                    else:
                        sql_artifact["repaired_sql"] = repaired_artifact.get("sql")
                        sql_artifact["repair_error"] = repaired_artifact.get("error")

        return [sql_artifact]

    def _build_chart_data_artifacts(
        self,
        message: str,
        context_cards: list[dict[str, Any]],
        filter_state: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        chart_cards = [
            card
            for card in context_cards
            if card.get("type") == "chart" and card.get("id")
        ]
        scored: list[tuple[int, int, dict[str, Any]]] = []
        terms = self._message_terms(message)

        for index, card in enumerate(chart_cards):
            chart_id = card.get("id")
            if not isinstance(chart_id, (int, str)):
                continue
            chart = ChartDAO.find_by_id(chart_id)
            if not chart:
                continue
            artifact = self._chart_data_artifact(chart, terms, filter_state)
            if not artifact:
                continue
            relevance = self._artifact_relevance(artifact, terms)
            artifact["relevance"] = relevance
            scored.append((relevance, -index, artifact))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        artifacts: list[dict[str, Any]] = []
        for position, (relevance, _index, artifact) in enumerate(scored):
            if position >= MAX_CHART_DATA_ARTIFACTS:
                break
            if relevance <= 0 and position > 0:
                continue
            artifacts.append(artifact)
        return artifacts

    def _chart_data_artifact(
        self,
        chart: Slice,
        terms: list[str],
        filter_state: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        try:
            query_context = chart.get_query_context()
            if not query_context:
                return None
            query_context.force = False
            filter_count = self._apply_filter_state_to_query_context(
                query_context, filter_state
            )

            from superset.commands.chart.data.get_data_command import ChartDataCommand

            command = ChartDataCommand(query_context)
            command.validate()
            payload = command.run()
            rows = self._extract_chart_rows(payload)
            if not rows:
                return None
            columns = [{"name": key, "type": "object"} for key in rows[0]]
            artifact: dict[str, Any] = {
                "type": "chart_data",
                "title": chart.slice_name,
                "viz_type": chart.viz_type,
                "dataset_name": chart.datasource_name,
                "columns": columns,
                "rows": self._best_rows(rows, terms),
                "row_count": len(rows),
            }
            if filter_count == 0:
                artifact["preview_url"] = (
                    f"/explore/?slice_id={chart.id}&standalone=1&height=320"
                )
            return artifact
        except Exception as ex:  # pylint: disable=broad-exception-caught
            logger.info("Unable to load chatbot chart data for %s: %s", chart.id, ex)
            return None

    def _apply_filter_state_to_query_context(
        self,
        query_context: Any,
        filter_state: dict[str, Any] | None,
    ) -> int:
        if not filter_state:
            return 0

        filters = self._query_context_filters(filter_state)
        if not filters:
            return 0

        applied = 0
        for query in getattr(query_context, "queries", []):
            query_filters = getattr(query, "filter", [])
            for filter_item in filters:
                if self._has_query_filter(query_filters, filter_item):
                    continue
                query_filters.append(filter_item)
                applied += 1
            query.filter = query_filters
        return applied

    def _query_context_filters(  # noqa: C901
        self,
        filter_state: dict[str, Any],
    ) -> list[dict[str, Any]]:
        query_filters: list[dict[str, Any]] = []
        for value in filter_state.values():
            if not isinstance(value, dict):
                continue
            extra_form_data = value.get("extraFormData") or {}
            native_filters = extra_form_data.get("filters") or []
            adhoc_filters = extra_form_data.get("adhoc_filters") or []
            time_range = extra_form_data.get("time_range")

            if isinstance(native_filters, list):
                for native_filter in native_filters:
                    if not isinstance(native_filter, dict):
                        continue
                    column = native_filter.get("col")
                    operator = native_filter.get("op")
                    filter_value = native_filter.get("val")
                    if column and operator and filter_value not in (None, [], ""):
                        query_filters.append(
                            {"col": column, "op": operator, "val": filter_value}
                        )

            if isinstance(adhoc_filters, list):
                for adhoc_filter in adhoc_filters:
                    if not isinstance(adhoc_filter, dict):
                        continue
                    column = adhoc_filter.get("subject")
                    operator = adhoc_filter.get("operator")
                    filter_value = adhoc_filter.get("comparator")
                    if column and operator and filter_value not in (None, [], ""):
                        query_filters.append(
                            {"col": column, "op": operator, "val": filter_value}
                        )

            if time_range:
                query_filters.append(
                    {"col": "__time", "op": "TEMPORAL_RANGE", "val": time_range}
                )
        return self._dedupe_query_filters(query_filters)

    def _dedupe_query_filters(
        self,
        filters: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        seen: set[str] = set()
        deduped: list[dict[str, Any]] = []
        for filter_item in filters:
            key = json.dumps(filter_item, sort_keys=True, default=str)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(filter_item)
        return deduped

    def _has_query_filter(
        self,
        query_filters: list[dict[str, Any]],
        filter_item: dict[str, Any],
    ) -> bool:
        filter_key = json.dumps(filter_item, sort_keys=True, default=str)
        return any(
            json.dumps(existing, sort_keys=True, default=str) == filter_key
            for existing in query_filters
        )

    def _extract_chart_rows(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        for query in payload.get("queries", []):
            data = query.get("data")
            if isinstance(data, dict):
                records = data.get("records") or data.get("rows")
                if isinstance(records, list):
                    rows = [
                        row if isinstance(row, dict) else {"value": row}
                        for row in records
                    ]
                    self._sanitize_rows(rows)
                    return rows
            if isinstance(data, list):
                rows = [
                    row if isinstance(row, dict) else {"value": row} for row in data
                ]
                self._sanitize_rows(rows)
                return rows
        return []

    def _best_rows(
        self,
        rows: list[dict[str, Any]],
        terms: list[str],
    ) -> list[dict[str, Any]]:
        def row_score(row: dict[str, Any]) -> int:
            text = json.dumps(row, default=str).lower()
            return sum(1 for term in terms if term in text)

        ranked = sorted(rows, key=row_score, reverse=True)
        matched = [row for row in ranked if row_score(row) > 0]
        return (matched or ranked)[:MAX_CHART_DATA_ROWS]

    def _artifact_relevance(
        self,
        artifact: dict[str, Any],
        terms: list[str],
    ) -> int:
        text = json.dumps(
            {
                "title": artifact.get("title"),
                "viz_type": artifact.get("viz_type"),
                "dataset_name": artifact.get("dataset_name"),
                "rows": artifact.get("rows"),
            },
            default=str,
        ).lower()
        return sum(1 for term in terms if term in text)

    def _chart_artifacts_answer_request(
        self,
        message: str,
        artifacts: list[dict[str, Any]],
    ) -> bool:
        if not any(int(artifact.get("relevance") or 0) > 0 for artifact in artifacts):
            return False

        condition_terms = self._chart_condition_terms(message)
        if not condition_terms:
            return True

        evidence_text = " ".join(
            json.dumps(
                {
                    "title": artifact.get("title"),
                    "rows": artifact.get("rows"),
                    "columns": artifact.get("columns"),
                },
                default=str,
            ).lower()
            for artifact in artifacts
        )
        return all(term in evidence_text for term in condition_terms)

    def _chart_condition_terms(self, message: str) -> list[str]:
        optional_terms = {
            "answer",
            "bottom",
            "cars",
            "chart",
            "data",
            "give",
            "item",
            "items",
            "many",
            "much",
            "number",
            "product",
            "products",
            "quantity",
            "show",
            "sold",
            "sales",
            "top",
            "total",
            "unit",
            "units",
            "value",
            "values",
        }
        return [
            term
            for term in self._message_terms(message)
            if term not in optional_terms and not term.isdigit()
        ]

    def _explicit_sql_requested(self, message: str) -> bool:
        return bool(EXPLICIT_SQL_RE.search(message))

    def _looks_like_sql_request(
        self,
        message: str,
        context_cards: list[dict[str, Any]],
    ) -> bool:
        has_dataset = any(card.get("type") == "dataset" for card in context_cards)
        has_chart_dataset = any(
            card.get("type") == "chart" and card.get("metadata", {}).get("datasource")
            for card in context_cards
        )
        return bool(
            (has_dataset or has_chart_dataset)
            and (self._explicit_sql_requested(message) or SQL_INTENT_RE.search(message))
        )

    def _best_dataset(self, context_cards: list[dict[str, Any]]) -> SqlaTable | None:
        for card in context_cards:
            if card.get("type") == "dataset":
                dataset_id = card.get("id")
                if not isinstance(dataset_id, (int, str)):
                    continue
                dataset = DatasetDAO.find_by_id(dataset_id)
                if dataset:
                    return dataset

        for card in context_cards:
            if card.get("type") != "chart":
                continue
            chart_id = card.get("id")
            if not isinstance(chart_id, (int, str)):
                continue
            chart = ChartDAO.find_by_id(chart_id)
            datasource = getattr(chart, "datasource", None) if chart else None
            if isinstance(datasource, SqlaTable):
                return datasource
        return None

    def _dataset_sql_context(self, dataset: SqlaTable) -> dict[str, Any]:
        columns = [
            {
                "name": column.column_name,
                "type": column.type,
                "is_temporal": bool(column.is_dttm),
            }
            for column in list(dataset.columns)[:80]
        ]
        metrics = [
            {"name": metric.metric_name, "expression": metric.expression}
            for metric in list(dataset.metrics)[:40]
        ]
        return {
            "id": dataset.id,
            "name": dataset.table_name,
            "schema": dataset.schema,
            "catalog": dataset.catalog,
            "database_id": dataset.database.id if dataset.database else None,
            "database_name": (
                dataset.database.database_name if dataset.database else None
            ),
            "database_engine": (
                dataset.database.db_engine_spec.engine if dataset.database else None
            ),
            "sql_lab_source": (
                f"{dataset.schema}.{dataset.table_name}"
                if dataset.schema and not dataset.sql
                else dataset.table_name
            ),
            "is_virtual": bool(dataset.sql),
            "sql": dataset.sql,
            "columns": columns,
            "metrics": metrics,
        }

    def _sql_artifact_failed(self, artifact: dict[str, Any]) -> bool:
        return str(artifact.get("status") or "").lower() in {
            "error",
            "failed",
            "stopped",
            "blocked",
        } or bool(artifact.get("error"))

    def _repair_sql_artifact(
        self,
        artifact: dict[str, Any],
        message: str,
        page_context: PageContext,
        context_summary: str,
        dataset: SqlaTable,
        filter_state: dict[str, Any] | None,
        api_key: str | None,
    ) -> dict[str, Any]:
        row_limit = current_app.config["CHATBOT_SQL_ROW_LIMIT"]
        filter_context = self._dashboard_filter_context(page_context, filter_state)
        repair_prompt = (
            "Repair one PostgreSQL-compatible read-only SQL query for Apache "
            "Superset SQL Lab. Return strict JSON only with keys: title, sql, "
            "explanation. Use only SELECT or WITH. Do not use INSERT, UPDATE, "
            "DELETE, DROP, ALTER, CREATE, CTAS, or multiple statements. Use only "
            "the provided dataset, columns, and metrics. Fix the SQL using the "
            "database error and preserve all available or active dashboard "
            "filters provided in "
            "Dashboard filters JSON. Prefer simple SELECT/GROUP BY/ORDER BY "
            "patterns over "
            "UNION/INTERSECT/EXCEPT unless strictly necessary. Add a LIMIT no higher "
            "than the configured limit unless the query is aggregate-only. If the "
            "user asked for multiple categories, include the category columns "
            "in SELECT "
            "and GROUP BY; do not return one combined total unless requested. Explicit "
            "user conditions override active dashboard filter values when they target "
            "the same business field. If it "
            "cannot be repaired safely, return an empty sql string."
        )
        user_content = (
            f"Current page: {page_context.pathname}\n"
            f"Context summary: {context_summary}\n"
            "Dataset JSON: "
            f"{json.dumps(self._dataset_sql_context(dataset), default=str)}\n"
            f"Dashboard filters JSON: {json.dumps(filter_context, default=str)}\n"
            f"Row limit: {row_limit}\n"
            f"User request: {message}\n"
            f"Failed SQL: {artifact.get('sql') or ''}\n"
            f"Database error: {artifact.get('error') or ''}"
        )
        try:
            content = self._request_model_json(
                system_prompt=repair_prompt,
                user_content=user_content,
                api_key=api_key,
            )
            payload = self._extract_json_object(content)
        except requests.RequestException as ex:
            logger.info("Chatbot SQL repair failed: %s", ex)
            return {}

        sql = self._clean_sql(str(payload.get("sql", "")))
        return {
            "type": "sql",
            "title": str(
                payload.get("title") or artifact.get("title") or "SQL preview"
            ),
            "dataset_id": dataset.id,
            "dataset_name": dataset.table_name,
            "database_id": dataset.database.id if dataset.database else None,
            "schema": dataset.schema,
            "sql": sql,
            "original_sql": artifact.get("sql"),
            "original_error": artifact.get("error"),
            "explanation": str(payload.get("explanation") or ""),
            "status": "draft",
        }

    def _generate_sql_artifact(
        self,
        message: str,
        page_context: PageContext,
        context_summary: str,
        dataset: SqlaTable,
        filter_state: dict[str, Any] | None,
        api_key: str | None,
    ) -> dict[str, Any]:
        row_limit = current_app.config["CHATBOT_SQL_ROW_LIMIT"]
        dataset_context = self._dataset_sql_context(dataset)
        filter_context = self._dashboard_filter_context(page_context, filter_state)
        sql_prompt = (
            "Create one read-only SQL query for Apache Superset SQL Lab. "
            "Return strict JSON only with keys: title, sql, explanation. "
            "Use only SELECT or WITH. Do not use INSERT, UPDATE, DELETE, DROP, "
            "ALTER, CREATE, CTAS, or multiple statements. Use the provided dataset "
            "as the SQL Lab source. Prefer the sql_lab_source value for physical "
            "tables and the virtual dataset SQL for virtual datasets. Apply explicit "
            "user conditions such as years, product "
            "lines, countries, statuses, and available or active dashboard filters "
            "provided in Dashboard filters JSON. Explicit user conditions override "
            "active dashboard filter values when they target the same business field. "
            "When the user mentions an available "
            "filter name such as State, use that filter's target column even if no "
            "active filter value is selected. For text conditions, use "
            "case-insensitive "
            "matching and correct obvious spelling variants, such as Qweensland to "
            "Queensland. For business "
            "phrases like products sold, items sold, quantity sold, or total sold, "
            "prefer summing the relevant quantity/items metric or column instead of "
            "counting records. When the user asks for values for multiple categories "
            "such as product lines, states, countries, statuses, or segments, include "
            "the requested category columns in SELECT and GROUP BY so each category "
            "gets its own row. Only return a single combined total when the user asks "
            "for a combined total. For year "
            "questions, use a temporal column from the dataset and filter to the "
            "requested calendar year. Prefer simple SELECT, GROUP BY, ORDER BY, "
            "window functions, and CASE expressions over UNION, INTERSECT, or "
            "EXCEPT unless strictly necessary. Add a LIMIT no higher than the "
            "configured limit unless the query is aggregate-only. If the "
            "request cannot be "
            "answered from the dataset, return an empty sql string."
        )
        user_content = (
            f"Current page: {page_context.pathname}\n"
            f"Context summary: {context_summary}\n"
            f"Dataset JSON: {json.dumps(dataset_context, default=str)}\n"
            f"Dashboard filters JSON: {json.dumps(filter_context, default=str)}\n"
            f"Row limit: {row_limit}\n\n"
            f"User request: {message}"
        )
        content = self._request_model_json(
            system_prompt=sql_prompt,
            user_content=user_content,
            api_key=api_key,
        )
        payload = self._extract_json_object(content)
        sql = self._clean_sql(str(payload.get("sql", "")))
        return {
            "type": "sql",
            "title": str(payload.get("title") or "SQL preview"),
            "dataset_id": dataset.id,
            "dataset_name": dataset.table_name,
            "database_id": dataset.database.id if dataset.database else None,
            "schema": dataset.schema,
            "sql": sql,
            "explanation": str(payload.get("explanation") or ""),
            "status": "draft",
        }

    def _request_model_json(
        self,
        system_prompt: str,
        user_content: str,
        api_key: str | None,
    ) -> str:
        base_url = current_app.config["CHATBOT_API_BASE_URL"].rstrip("/")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        response = requests.post(
            self._chat_completions_url(base_url),
            headers=headers,
            json={
                "model": current_app.config["CHATBOT_MODEL"],
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                "max_tokens": min(
                    current_app.config["CHATBOT_MAX_RESPONSE_TOKENS"],
                    1200,
                ),
                "temperature": 0,
            },
            timeout=current_app.config["CHATBOT_REQUEST_TIMEOUT"],
        )
        response.raise_for_status()
        data = response.json()
        content = data["choices"][0]["message"].get("content", "")
        return self._clean_model_content(str(content))

    def _execute_sql_artifact(
        self,
        artifact: dict[str, Any],
        dataset: SqlaTable,
    ) -> None:
        sql = str(artifact.get("sql") or "")
        database = dataset.database
        if not database:
            artifact["status"] = "error"
            artifact["error"] = "Dataset has no database."
            return

        try:
            if not self._is_safe_read_sql(sql, database.db_engine_spec.engine):
                artifact["status"] = "blocked"
                artifact["error"] = "Only a single read-only SELECT/WITH query can run."
                return

            row_limit = current_app.config["CHATBOT_SQL_ROW_LIMIT"]
            sql = self._normalize_sql_for_execution(sql)
            executable_sql = database.apply_limit_to_sql(sql, limit=row_limit)

            from superset_core.queries.types import QueryOptions, QueryStatus

            result = database.execute(
                executable_sql,
                QueryOptions(
                    catalog=dataset.catalog,
                    schema=dataset.schema,
                    limit=row_limit,
                    timeout_seconds=current_app.config["CHATBOT_SQL_TIMEOUT"],
                ),
            )
            artifact["sql"] = executable_sql
            artifact["status"] = result.status.value
            if result.status != QueryStatus.SUCCESS:
                artifact["error"] = result.error_message
                return

            rows, columns, execution_time = self._result_preview(result)
            artifact["rows"] = rows
            artifact["columns"] = columns
            artifact["row_count"] = len(rows)
            artifact["execution_time_ms"] = execution_time
        except Exception as ex:  # pylint: disable=broad-exception-caught
            logger.warning("Chatbot SQL execution failed: %s", ex)
            artifact["status"] = "error"
            artifact["error"] = str(ex)

    def _normalize_sql_for_execution(self, sql: str) -> str:
        sql = self._clean_sql(sql)
        sql = re.sub(r";\s*$", "", sql)
        return sql.strip()

    def _is_safe_read_sql(self, sql: str, engine: str) -> bool:
        script = SQLScript(sql, engine=engine)
        if len(script.statements) != 1 or script.has_mutation():
            return False
        return bool(re.match(r"^\s*(select|with)\b", script.format(), re.IGNORECASE))

    def _result_preview(
        self,
        result: Any,
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]], float | None]:
        for statement in reversed(result.statements):
            data = getattr(statement, "data", None)
            if data is None:
                continue

            execution_time = getattr(statement, "execution_time_ms", None)
            if hasattr(data, "to_dict") and hasattr(data, "columns"):
                rows = cast(list[dict[str, Any]], data.to_dict(orient="records"))
                self._sanitize_rows(rows)
                columns = [
                    {"name": str(column), "type": str(data[column].dtype)}
                    for column in data.columns
                ]
                return rows, columns, execution_time

            if isinstance(data, list):
                rows = [
                    row if isinstance(row, dict) else {"value": row} for row in data
                ]
                self._sanitize_rows(rows)
                columns = (
                    [{"name": key, "type": "object"} for key in rows[0]] if rows else []
                )
                return rows, columns, execution_time

        return [], [], None

    def _sanitize_rows(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            for key, value in row.items():
                if isinstance(value, Decimal):
                    row[key] = float(value) if value.is_finite() else None
                elif isinstance(value, float):
                    row[key] = value if math.isfinite(value) else None
                elif isinstance(value, (bytes, memoryview)):
                    raw = bytes(value) if isinstance(value, memoryview) else value
                    try:
                        row[key] = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        row[key] = raw.hex()
                elif not isinstance(value, (str, int, bool, type(None))):
                    row[key] = str(value)

    def _extract_json_object(self, content: str) -> dict[str, Any]:
        text = content.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", text, re.DOTALL)
            value = json.loads(match.group(0)) if match else {}
        return value if isinstance(value, dict) else {}

    def _clean_sql(self, sql: str) -> str:
        sql = sql.strip()
        sql = re.sub(r"^```(?:sql)?\s*", "", sql, flags=re.IGNORECASE)
        sql = re.sub(r"\s*```$", "", sql)
        return sql.strip()

    def _clean_model_content(self, content: str, strip: bool = True) -> str:
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
        return content.strip() if strip else content

    def _chat_completions_url(self, base_url: str) -> str:
        if base_url.endswith(("/v1", "/api/v1")):
            return f"{base_url}/chat/completions"
        return f"{base_url}/v1/chat/completions"

    def _safe_datetime(self, value: Any) -> str | None:
        if value is None:
            return None
        return str(value)
