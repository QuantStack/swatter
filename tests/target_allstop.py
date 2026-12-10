import threading


def spin(state):
    while not state["stop"]:
        state["count"] += 1


def main():
    state = {"stop": False, "count": 0}
    spinner = threading.Thread(target=spin, args=(state,), name="spinner")
    spinner.start()
    while state["count"] < 1000:
        pass
    state["stop"] = True
    spinner.join()
    return state


main()
