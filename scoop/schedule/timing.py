import random
from datetime import date


def random_date(year: int, rng: random.Random) -> date:
    start_of_year = date(year, 1, 1)
    end_of_year = date(year, 12, 31)
    return date.fromordinal(
        rng.randint(start_of_year.toordinal(), end_of_year.toordinal())
    )
