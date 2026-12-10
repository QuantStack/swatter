def fail(x):
    if x > 1:
        raise ValueError(f"bad {x}")
    return x


def main():
    try:
        fail(5)
    except ValueError:
        pass
    fail(7)


main()
