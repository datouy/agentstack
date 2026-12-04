"""Small LangGraph graph captured through its normal OpenAI-compatible HTTP calls."""

from __future__ import annotations

from typing import TypedDict

from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph


class State(TypedDict):
    question: str
    answer: str


def answer(state: State) -> State:
    response = ChatOpenAI(model="gpt-4o-mini", temperature=0).invoke(state["question"])
    return {"question": state["question"], "answer": str(response.content)}


def build_graph():
    graph = StateGraph(State)
    graph.add_node("answer", answer)
    graph.add_edge(START, "answer")
    graph.add_edge("answer", END)
    return graph.compile()


if __name__ == "__main__":
    result = build_graph().invoke({"question": "Explain the repository risk.", "answer": ""})
    print(result["answer"])
