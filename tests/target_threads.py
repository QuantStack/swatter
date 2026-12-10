import threading


def work(n):
    result = n * 2
    return result


def spin(stop):
    count = 0
    while not stop.is_set():
        count += 1
    return count


def main():
    worker = threading.Thread(target=work, args=(21,), name="worker")
    worker.start()
    worker.join()
    stop = threading.Event()
    spinner = threading.Thread(target=spin, args=(stop,), name="spinner")
    spinner.start()
    stop.wait(2)
    stop.set()
    spinner.join()


main()
