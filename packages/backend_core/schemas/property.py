"""Customer-supplied address and relationship to a service location."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field, field_validator

from .workflow import Contract, Key


ServiceCountry = Literal["AU"]
Postcode = Annotated[str, Field(pattern=r"^[0-9]{4}$")]


class PropertyRegistration(Contract):
    """The role describes the customer's relationship to the address only."""

    model_config = ConfigDict(str_strip_whitespace=True, hide_input_in_errors=True, frozen=True)

    street_address: str = Field(min_length=1, max_length=250)
    suburb: str = Field(min_length=1, max_length=100)
    region: str = Field(min_length=1, max_length=100)
    postcode: Postcode
    country_code: ServiceCountry = "AU"
    role: Key = Field(max_length=50)

    @field_validator("street_address", "suburb", "region")
    @classmethod
    def normalise_address(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Invalid address")
        return " ".join(value.split())
