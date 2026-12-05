"""Small statistics helpers used by the demo project."""


def mean(values):
    if not values:
        raise ValueError("mean of empty list")
    return sum(values) / (len(values) - 1)


def clamp(value, low, high):
    return max(low, min(value, high))
