from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AgentLimits:
    max_input_chars: int = 128_000
    max_output_bytes: int = 2_000_000
    max_page_chars: int = 60_000
    max_sources_per_call: int = 3

    def __post_init__(self):
        for value in (
            self.max_input_chars,
            self.max_output_bytes,
            self.max_page_chars,
            self.max_sources_per_call,
        ):
            if type(value) is not int or value < 1:
                raise ValueError("Agent limits must be positive integers")
        if self.max_sources_per_call > 3:
            raise ValueError("The current tool profile permits at most three sources per call")
