#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <string.h>

static int
hexval(Py_UCS1 c)
{
    if (c >= '0' && c <= '9')
        return c - '0';
    if (c >= 'a' && c <= 'f')
        return c - 'a' + 10;
    if (c >= 'A' && c <= 'F')
        return c - 'A' + 10;
    return -1;
}

static int
has_escape(const Py_UCS1 *s, Py_ssize_t n)
{
    /* For short query components, avoid calling memchr twice. */
    if (n > 12)
        return memchr(s, '%', n) || memchr(s, '+', n);
    for (Py_ssize_t i = 0; i < n; i++)
        if (s[i] == '%' || s[i] == '+')
            return 1;
    return 0;
}

static PyObject *
unquote(PyObject *qs, const Py_UCS1 *s, Py_ssize_t start, Py_ssize_t end)
{
    Py_ssize_t n = end - start, m = 0;
    if (!has_escape(s + start, n))
        return PyUnicode_Substring(qs, start, end);
    char stack[256];
    char *buf = n <= (Py_ssize_t)sizeof(stack) ? stack : PyMem_Malloc(n);
    if (buf == NULL)
        return PyErr_NoMemory();
    for (Py_ssize_t i = start; i < end; i++) {
        int hi, lo;
        if (s[i] == '%' && end - i > 2 && (hi = hexval(s[i + 1])) >= 0
                && (lo = hexval(s[i + 2])) >= 0) {
            buf[m++] = (char)(hi << 4 | lo);
            i += 2;
        }
        else {
            buf[m++] = s[i] == '+' ? ' ' : (char)s[i];
        }
    }
    PyObject *out = PyUnicode_DecodeUTF8(buf, m, "replace");
    if (buf != stack)
        PyMem_Free(buf);
    return out;
}

static int
append_value(PyObject *groups, PyObject *key, PyObject *value)
{
    /* The fresh dictionary and its lists are private until the scan ends. */
    PyObject *items = PyDict_GetItemWithError(groups, key);
    if (items != NULL)
        return PyList_Append(items, value);
    if (PyErr_Occurred())
        return -1;
    items = PyList_New(1);
    if (items == NULL)
        return -1;
    PyList_SET_ITEM(items, 0, Py_NewRef(value));
    int result = PyDict_SetItem(groups, key, items);
    Py_DECREF(items);
    return result;
}

static inline PyObject *
query_dict(PyObject *qs, PyObject *repeated)
{
    PyObject *out = PyDict_New();
    if (out == NULL)
        return NULL;
    const Py_UCS1 *s = PyUnicode_1BYTE_DATA(qs);
    Py_ssize_t n = PyUnicode_GET_LENGTH(qs);
    for (Py_ssize_t start = 0, end; start < n; start = end + 1) {
        const Py_UCS1 *amp = memchr(s + start, '&', n - start);
        end = amp ? amp - s : n;
        if (end == start)
            continue;
        const Py_UCS1 *eq = memchr(s + start, '=', end - start);
        Py_ssize_t mid = eq ? eq - s : end;
        PyObject *key = unquote(qs, s, start, mid);
        if (key == NULL) {
            Py_DECREF(out);
            return NULL;
        }
        if (repeated != NULL) {
            int wanted = PySet_Contains(repeated, key);
            if (wanted <= 0) {
                Py_DECREF(key);
                if (wanted < 0) {
                    Py_DECREF(out);
                    return NULL;
                }
                continue;
            }
        }
        PyObject *value = unquote(qs, s, eq ? mid + 1 : end, end);
        int failed = value == NULL || (repeated == NULL
            ? PyDict_SetItem(out, key, value)
            : append_value(out, key, value)) < 0;
        Py_DECREF(key);
        Py_XDECREF(value);
        if (failed) {
            Py_DECREF(out);
            return NULL;
        }
    }
    return out;
}

static PyObject *
parse_query(PyObject *module, PyObject *qs)
{
    if (!PyUnicode_Check(qs)) {
        PyErr_SetString(PyExc_TypeError, "query string must be str");
        return NULL;
    }
    if (!PyUnicode_IS_ASCII(qs))
        return PyObject_CallMethod(module, "_parse_unicode", "O", qs);
    return query_dict(qs, NULL);
}

static PyObject *
group_query(PyObject *module, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 2 || !PyUnicode_CheckExact(args[0]) ||
            !PyUnicode_IS_ASCII(args[0]) || !PySet_CheckExact(args[1]))
        Py_RETURN_NONE;
    return query_dict(args[0], args[1]);
}

/* Canonical signed decimals only. Other spellings go through msgspec. */
static PyObject *
decimal_value(PyObject *raw)
{
    if (!PyUnicode_CheckExact(raw) || !PyUnicode_IS_ASCII(raw))
        Py_RETURN_NONE;
    Py_ssize_t n = PyUnicode_GET_LENGTH(raw);
    const Py_UCS1 *s = PyUnicode_1BYTE_DATA(raw);
    int negative = n && s[0] == '-';
    if (n <= negative || (n > negative + 1 && s[negative] == '0'))
        Py_RETURN_NONE;
    if (n > 19) {
        /* Stay below CPython's minimum configurable decimal digit limit. */
        if (n > 512)
            Py_RETURN_NONE;
        for (Py_ssize_t i = negative; i < n; i++)
            if (s[i] < '0' || s[i] > '9')
                Py_RETURN_NONE;
        return PyLong_FromUnicodeObject(raw, 10);
    }
    /* 19 unsigned digits or a sign and 18 digits fit without overflow. */
    unsigned long long value = 0;
    for (Py_ssize_t i = negative; i < n; i++) {
        unsigned digit = s[i] - '0';
        if (digit > 9)
            Py_RETURN_NONE;
        value = value * 10 + digit;
    }
    if (negative)
        return PyLong_FromLongLong(-(long long)value);
    return PyLong_FromUnsignedLongLong(value);
}

/* None requests full msgspec conversion, including its validation errors. */
static PyObject *
field_value(PyObject *values, PyObject *field)
{
    if (!PyTuple_CheckExact(field) ||
            (PyTuple_GET_SIZE(field) != 2 && PyTuple_GET_SIZE(field) != 3))
        Py_RETURN_NONE;
    PyObject *name = PyTuple_GET_ITEM(field, 0);
    PyObject *kind = PyTuple_GET_ITEM(field, 1);
    if (!PyUnicode_CheckExact(name) ||
            (kind != (PyObject *)&PyLong_Type && kind != (PyObject *)&PyUnicode_Type))
        Py_RETURN_NONE;
    PyObject *raw = PyDict_GetItemWithError(values, name);
    if (raw == NULL) {
        if (PyErr_Occurred())
            return NULL;
        if (PyTuple_GET_SIZE(field) == 3) {
            PyObject *fallback = PyTuple_GET_ITEM(field, 2);
            if ((PyObject *)Py_TYPE(fallback) == kind)
                return Py_NewRef(fallback);
        }
        Py_RETURN_NONE;
    }
    if (kind == (PyObject *)&PyLong_Type)
        return decimal_value(raw);
    if (!PyUnicode_CheckExact(raw))
        Py_RETURN_NONE;
    return Py_NewRef(raw);
}

static PyObject *
convert_fields(PyObject *values, PyObject *fields)
{
    /* msgspec validates unknown keys too, including Unicode errors. */
    Py_ssize_t pos = 0;
    PyObject *key;
    while (PyDict_Next(values, &pos, &key, NULL)) {
        if (!PyUnicode_CheckExact(key) || !PyUnicode_IS_ASCII(key))
            Py_RETURN_NONE;
    }
    PyObject *out = PyDict_New();
    if (out == NULL)
        return NULL;
    for (Py_ssize_t i = 0; i < PyTuple_GET_SIZE(fields); i++) {
        PyObject *field = PyTuple_GET_ITEM(fields, i);
        PyObject *value = field_value(values, field);
        int failed = value == NULL || value == Py_None ||
            PyDict_SetItem(out, PyTuple_GET_ITEM(field, 0), value) < 0;
        Py_XDECREF(value);
        if (failed) {
            Py_DECREF(out);
            if (PyErr_Occurred())
                return NULL;
            Py_RETURN_NONE;
        }
    }
    return out;
}

static PyObject *
bind_fields(PyObject *module, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 2 || !PyDict_CheckExact(args[0]) || !PyTuple_CheckExact(args[1]))
        Py_RETURN_NONE;
#ifdef Py_GIL_DISABLED
    /* Iteration and borrowed lookups must see an immutable snapshot. */
    PyObject *snapshot = PyDict_Copy(args[0]);
    if (snapshot == NULL)
        return NULL;
    PyObject *result = convert_fields(snapshot, args[1]);
    Py_DECREF(snapshot);
    return result;
#else
    return convert_fields(args[0], args[1]);
#endif
}

static PyMethodDef methods[] = {
    {"bind_fields", (PyCFunction)bind_fields, METH_FASTCALL, NULL},
    {"parse_query", parse_query, METH_O, NULL},
    {"group_query", (PyCFunction)group_query, METH_FASTCALL, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    .m_name = "rapis._speedups",
    .m_size = -1,
    .m_methods = methods,
};

PyMODINIT_FUNC
PyInit__speedups(void)
{
    PyObject *query = PyImport_ImportModule("rapis._query");
    if (query == NULL)
        return NULL;
    PyObject *fallback = PyObject_GetAttrString(query, "parse_query");
    Py_DECREF(query);
    if (fallback == NULL)
        return NULL;
    PyObject *m = PyModule_Create(&module);
    if (m != NULL && PyModule_AddObjectRef(m, "_parse_unicode", fallback) < 0)
        Py_CLEAR(m);
    Py_DECREF(fallback);
#ifdef Py_GIL_DISABLED
    if (m != NULL && PyUnstable_Module_SetGIL(m, Py_MOD_GIL_NOT_USED) < 0) {
        Py_DECREF(m);
        return NULL;
    }
#endif
    return m;
}
