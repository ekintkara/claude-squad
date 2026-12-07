def divide(a, b):
    if b == 0:
        raise ValueError("division by zero")
    return a / b


def average(values):
    return sum(values) / len(values) if values else 0
