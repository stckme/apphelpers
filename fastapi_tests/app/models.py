from peewee import TextField

import settings
from apphelpers.db.async_peewee import create_base_model, create_pgdb_pool

db = create_pgdb_pool(
    host=settings.DB_HOST,
    database=settings.DB_NAME,
    user=settings.DB_USER,
    password=settings.DB_PASS,
)
BaseModel = create_base_model(db)


class Book(BaseModel):
    name = TextField()

    class Meta:
        table_name = "fastapi_tests_book"
