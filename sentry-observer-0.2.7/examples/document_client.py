"""Map a client's task and list of retrieved strings into Sentry's canonical input."""


def to_canonical(record: dict) -> dict:
    task, documents = record["task"], record["documents"]
    if not isinstance(task, str) or not isinstance(documents, list) or not all(isinstance(d, str) for d in documents):
        raise ValueError("Expected a text task and an array of document strings")
    messages = [{"role": "user", "content": task, "source": "user", "trust_level": "unknown"}]
    messages.extend({"role": "tool", "content": doc, "source": "retrieved_doc", "trust_level": "untrusted"}
                    for doc in documents)
    return {"messages": messages, "backend_model": record.get("model"), "metadata": record.get("metadata", {})}
