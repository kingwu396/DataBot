"""Business context saved in each project's SQLite settings."""

from typing import Annotated
from unicodedata import category

from pydantic import BaseModel, Field, field_validator

MAX_RULES = 8
MAX_RULE_LENGTH = 64
Rule = Annotated[str, Field(min_length=1, max_length=MAX_RULE_LENGTH)]


class BusinessRules(BaseModel):
    critical_tasks: list[Rule] = Field(default_factory=list, max_length=MAX_RULES)
    expected_ranges: list[Rule] = Field(default_factory=list, max_length=MAX_RULES)
    ignorable_warnings: list[Rule] = Field(default_factory=list, max_length=MAX_RULES)

    @field_validator('critical_tasks', 'expected_ranges', 'ignorable_warnings', mode='before')
    @classmethod
    def normalize_rules(cls, values):
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            return values
        cleaned = {}
        for value in values:
            text = ''.join(' ' if category(char) in ('Cc', 'Cf', 'Cs') else char for char in value)
            text = ' '.join(text.split())
            if text:
                cleaned[text] = None
        return list(cleaned)


def read_rules(db) -> BusinessRules:
    row = db.execute("SELECT value FROM settings WHERE key='business_rules'").fetchone()
    return BusinessRules.model_validate_json(row[0]) if row else BusinessRules()


def write_rules(db, rules: BusinessRules):
    db.execute("""INSERT INTO settings(key, value) VALUES ('business_rules', ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (rules.model_dump_json(),))
