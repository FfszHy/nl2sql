from typing import Annotated

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from app.core.errors import AgentError
from app.core.state import ClarificationQuestion, Identifier, MetricRef, StrictModel
from app.core.temporal import parse_snapshot_date


class ClarificationInput(StrictModel):
    questions: list[ClarificationQuestion] = Field(default_factory=list, min_length=1, max_length=3)
    relationship_group: Identifier | None = Field(
        default=None, description="A relationship_group returned by find_join_paths. The server generates the choices.",
    )
    metric_ref: MetricRef | None = Field(
        default=None, description="One fully read catalog metric version to confirm with the user when the original measure remains ambiguous.",
    )

    @model_validator(mode="after")
    def one_clarification_mode(self) -> "ClarificationInput":
        if sum(map(bool, (self.questions, self.relationship_group, self.metric_ref))) != 1:
            raise PydanticCustomError("clarification_mode", "Supply one of questions, relationship_group or metric_ref.")
        return self


class ResumeInput(StrictModel):
    answers: dict[Identifier, Annotated[list[Identifier], Field(min_length=1, max_length=8)]] = Field(
        min_length=1, max_length=3,
    )


def verify_clarification(questions: list[dict], answers: dict[str, list[str]]) -> list[dict]:
    if set(answers) != {question["id"] for question in questions}:
        raise AgentError("INVALID_CLARIFICATION", "请回答本次澄清中的所有问题。", 422)
    selections = []
    for question in questions:
        options = {option["id"]: option["label"] for option in question["options"]}
        selected = answers[question["id"]]
        if question.get("input_type") == "date":
            if len(selected) != 1 or parse_snapshot_date(selected[0]) is None:
                raise AgentError("INVALID_CLARIFICATION", "请输入有效的 YYYY-MM-DD 日期。", 422)
            options = {selected[0]: selected[0]}
        if (not selected or len(set(selected)) != len(selected) or not set(selected) <= set(options)
                or (not question["multiple"] and len(selected) != 1)):
            raise AgentError("INVALID_CLARIFICATION", "所选答案超出澄清问题的选项范围。", 422)
        selections.append({
            "id": question["id"], "prompt": question["prompt"], "option_ids": selected,
            "answer_labels": [options[option] for option in selected],
        })
    return selections
