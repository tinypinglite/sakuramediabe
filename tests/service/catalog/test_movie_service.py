from src.model import Movie, MovieSeries
from src.schema.catalog.movies import MovieCollectionMarkType
from src.service.catalog import movie_query_service, movie_service


def test_list_movies_by_series_only_returns_series_movies(test_db):
    series = MovieSeries.create(name="Only series")
    Movie.create(
        movie_number="SER-001",
        title="SER-001",
        series=series,
        is_collection=False,
    )
    Movie.create(
        movie_number="SER-002",
        title="SER-002",
        is_collection=False,
    )

    response = movie_query_service.list_movies_by_series(series_id=series.id)

    assert response.total == 1
    assert [item.movie_number for item in response.items] == ["SER-001"]


def test_manual_collection_mark_writes_host_owner(test_db):
    movie = Movie.create(
        movie_number="ABP-001",
        title="ABP-001",
        is_collection=True,
    )

    response = movie_service.mark_movie_collection_type(
        ["abp-001"], MovieCollectionMarkType.SINGLE
    )

    assert response.updated_count == 1
    movie = Movie.get_by_id(movie.id)
    assert movie.is_collection is False
    assert movie.field_owners == {"is_collection": "host:manual"}


def test_stream_search_and_upsert_handles_existing_blacklisted_movie(test_db):
    from src.service.catalog import movie_metadata_service

    Movie.create(
        movie_number="BLK-001",
        title="Blacklisted",
        is_blacklisted=True,
    )

    events = list(movie_metadata_service.stream_search_and_upsert_movie("blk-001"))

    assert events[0][0] == "search_started"
    assert events[-1][0] == "completed"
    assert events[-1][1]["success"] is True
    assert events[-1][1]["stats"]["already_exists_count"] == 1
    assert events[-1][1]["movies"][0]["movie_number"] == "BLK-001"
