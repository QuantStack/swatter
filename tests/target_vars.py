class Point:
    def __init__(self, x, y):
        self.x = x
        self.y = y


def main():
    data = {"name": "Ada", "langs": ["en", "fr"], "where": Point(1, 2)}
    count = 3
    return data, count


main()
