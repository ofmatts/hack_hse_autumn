from cpython.unicode cimport Py_UNICODE_ISSPACE, PyUnicode_4BYTE_KIND, PyUnicode_FromKindAndData


def normalize_excerpt(str text not None, int limit=1200) -> str:
    if not 1 <= limit <= 1200:
        raise ValueError("limit must be between 1 and 1200")

    cdef Py_UCS4 char
    cdef bint space = False
    cdef Py_UCS4 excerpt[1200]
    cdef int length = 0

    # Добавляем пробел только вместе со следующим символом. Так обрезка
    # по лимиту не оставляет пробел в конце и не требует читать остаток строки.
    for char in text:
        if Py_UNICODE_ISSPACE(char):
            space = True
            continue
        if space and length:
            if length + 1 == limit:
                break
            excerpt[length] = 0x20
            length += 1
        excerpt[length] = char
        length += 1
        if length == limit:
            break
        space = False
    return PyUnicode_FromKindAndData(PyUnicode_4BYTE_KIND, excerpt, length)
