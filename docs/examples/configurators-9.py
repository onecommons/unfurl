import unfurl
import tosca
from tosca import Attribute, Node

from unfurl.configurators.templates.prompt import PromptArtifact


class CalculatorOutputs(tosca.ToscaOutputs):
    product: int = Attribute()
    "The product of a and b"


# inheriting CalculatorOutputs declares "product" as an attribute that the outputs set
class Calculator(tosca.nodes.Root, CalculatorOutputs):
    a: int
    b: int

    def configure(self) -> CalculatorOutputs:
        return PromptArtifact(
            provider="claude",
            prompt="What is {{ SELF.a }} multiplied by {{ SELF.b }}?",
        ).execute()


calculator: Node = Calculator(
    "calculator",
    a=17,
    b=23,
)
