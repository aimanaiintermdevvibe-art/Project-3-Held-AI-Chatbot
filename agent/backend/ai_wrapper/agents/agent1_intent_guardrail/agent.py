from backend.ai_wrapper.agents.common import BaseAgent
from backend.ai_wrapper.contracts import IntentDecision
from backend.ai_wrapper.memory import MEMORY_NOTE, with_memory
from .prompt import LIBRARY_NOTE, SYSTEM_PROMPT
from .policy import has_immediate_crisis_language


class IntentGuardrailAgent(BaseAgent):
    name = "agent1_intent_guardrail"
    label = "Intent & Safety Guardrail"

    async def run(
        self, *, message: str, memory: dict | None = None, library_topics: dict[str, list[str]] | None = None,
    ) -> IntentDecision:
        """library_topics: the Library's topics and their collections, when the Library is
        available; the decision then also names the topics whose lessons would help."""
        if has_immediate_crisis_language(message):
            return IntentDecision(category="CRISIS", reasoning="Local safety check.")
        system = SYSTEM_PROMPT
        if library_topics:
            listed = "\n".join(f"- {topic}: {', '.join(collections)}" for topic, collections in library_topics.items())
            system += LIBRARY_NOTE.format(topics=listed)
        return await self.client.generate_structured(
            model=self.model,
            system=system + (MEMORY_NOTE if memory else ""),
            user_input=with_memory(message, memory),
            response_model=IntentDecision,
            thinking_level=self.thinking_level,
            api_key=self.api_key,
        )
