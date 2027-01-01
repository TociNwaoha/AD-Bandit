"""The campaign form a customer fills in once for every network."""

from typing import Literal, Self

from pydantic import BaseModel, Field, HttpUrl, model_validator


class Creative(BaseModel):
    headline: str = Field(min_length=1, max_length=90)
    body: str = Field(min_length=1, max_length=500)
    landing_url: HttpUrl


class Audience(BaseModel):
    countries: list[str] = Field(min_length=1, description="Two-letter country codes")
    min_age: int | None = Field(default=None, ge=18, le=65)
    max_age: int | None = Field(default=None, ge=18, le=65)
    keywords: list[str] = []

    @model_validator(mode="after")
    def _ages_in_order(self) -> Self:
        if self.min_age and self.max_age and self.min_age > self.max_age:
            raise ValueError("min_age must not be above max_age")
        return self


class Brief(BaseModel):
    goal: Literal["sales", "leads", "traffic"]
    # Networks restrict targeting for these topics by law, so the customer must always answer.
    special_category: Literal["none", "housing", "employment", "credit"]
    audience: Audience
    creatives: list[Creative] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _no_age_targeting_for_special_categories(self) -> Self:
        if self.special_category != "none" and (self.audience.min_age or self.audience.max_age):
            raise ValueError(f"age targeting is not allowed for {self.special_category} ads")
        return self
