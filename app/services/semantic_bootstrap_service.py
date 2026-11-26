from typing import Any

from app.services.schema_cache_service import fetch_schema_with_cache
from app.services.semantic_config_service import bootstrap_semantic_config


def run_semantic_bootstrap(data_source_id: str) -> dict[str, Any]:
    _, schema = fetch_schema_with_cache(data_source_id)
    config_result = bootstrap_semantic_config(data_source_id, schema)
    return {
        "auto_configured": True,
        "saved_table_count": config_result["saved_table_count"],
        "saved_field_count": config_result["saved_field_count"],
        "updated_at": config_result["updated_at"],
        "warning": None,
    }
