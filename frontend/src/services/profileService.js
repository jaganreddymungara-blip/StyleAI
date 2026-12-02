import axios from "axios";
import { API_BASE_URL } from "../config/api";


// =====================================================
// GET AUTH TOKEN
// =====================================================

const getToken = () => {

  const token = localStorage.getItem("token");

  if (!token) {
    throw new Error(
      "Authentication token not found. Please login again."
    );
  }

  return token;
};


// =====================================================
// AUTH HEADERS
// =====================================================

const getAuthHeaders = () => {

  const token = getToken();

  return {
    Authorization: `Bearer ${token}`,
  };
};


// =====================================================
// GET PROFILE
// =====================================================

export const getProfile = async () => {

  const response = await axios.get(
    `${API_BASE_URL}/profile/`,
    {
      headers: getAuthHeaders(),
    }
  );

  return response.data;
};


// =====================================================
// CREATE PROFILE
// =====================================================

export const createProfile = async (
  profileData
) => {

  const response = await axios.post(
    `${API_BASE_URL}/profile/`,
    profileData,
    {
      headers: {
        ...getAuthHeaders(),
        "Content-Type": "application/json",
      },
    }
  );

  return response.data;
};


// =====================================================
// UPDATE PROFILE
// =====================================================

export const updateProfile = async (
  profileData
) => {

  const response = await axios.put(
    `${API_BASE_URL}/profile/`,
    profileData,
    {
      headers: {
        ...getAuthHeaders(),
        "Content-Type": "application/json",
      },
    }
  );

  return response.data;
};


// =====================================================
// UPLOAD PROFILE PHOTO
// =====================================================

export const uploadProfilePhoto = async (
  file
) => {

  const formData = new FormData();

  formData.append(
    "file",
    file
  );

  const response = await axios.post(
    `${API_BASE_URL}/profile/photo`,
    formData,
    {
      headers: {
        ...getAuthHeaders(),
        "Content-Type": "multipart/form-data",
      },
    }
  );

  return response.data;
};


// =====================================================
// DELETE PROFILE PHOTO
// =====================================================

export const deleteProfilePhoto = async () => {

  const response = await axios.delete(
    `${API_BASE_URL}/profile/photo`,
    {
      headers: getAuthHeaders(),
    }
  );

  return response.data;
};